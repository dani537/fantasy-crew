"""
Muse Agent Bridge & Markdown Exporters (`muse_bridge.py`)
=========================================================
Channel-agnostic, Telegram-free conversational bridge designed for Meta Muse
(via GitHub Issues `💬 Chat Muse — Fantasy Champion` or `workflow_dispatch`):

Safety contract (by design):
  1. Read-only queries (`/estado`, `/once`, `/plan`, `/tesis`, `/clausulas`,
     `/pujas`, `/pendientes`, `/sniper`, `/resumen`, `/ayuda`) and free-form
     natural-language questions (ES / CA) NEVER execute live Biwenger mutations.
  2. Safe strategic memory directives (`/intocable`, `/transferible`, `/vender`,
     `/vetar`, `/objetivo`, `/nota`) persist rules in `StrategyMemoryLedger`
     with `source="MUSE"` without moving money or touching Biwenger immediately.
  3. Live-execution commands (`/aprobar`, `/rechazar`, `/clausular`,
     `/cancelar_puja`, `/recalcular`) are NEVER executed live from Muse:
     - `/recalcular` runs strictly in `DRY_RUN` simulation mode.
     - Other action commands return a clear notice pointing to manual execution
       in `tactical_pulse.yml`.
  4. Exports clean GitHub Markdown snapshots to `resultats/`:
     - `resultats/ultim.md` (latest Q&A with Muse)
     - `resultats/diari_ultim.md` (latest morning autopilot summary)
     - `resultats/sniper_ultim.md` (latest 06:57 pre-market-close sniper summary)
"""

from __future__ import annotations

import argparse
import datetime
import html
import json
import os
import re
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from src.config import GeneralSettings, GoogleSheetsConfig, StrategySettings, resolve_active_user_identity
from src.llm_endpoints.router import TieredLLMRouter
from src.tools.notifications.telegram_bot import LATEST_PLAN_PATH, TelegramDirectorBot
from src.tools.scheduler.pre_market_close import PRE_CLOSE_LATEST_PATH
from src.tools.strategy_engine.league_rules import LeagueRulesEngine
from src.tools.strategy_engine.strategy_memory import StrategyMemoryLedger


MUSE_BOT_MARKER = "<!-- muse-bot-reply -->"
DEFAULT_ULTIM_MD = "./resultats/ultim.md"
DEFAULT_DIARI_MD = "./resultats/diari_ultim.md"
DEFAULT_SNIPER_MD = "./resultats/sniper_ultim.md"
MADRID_TZ = ZoneInfo("Europe/Madrid")


def _now_madrid_str() -> str:
    return datetime.datetime.now(MADRID_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def html_to_github_markdown(raw_html: str) -> str:
    """Converts Telegram-style inline HTML into clean GitHub Flavored Markdown."""
    text = str(raw_html or "")
    text = re.sub(r"<\s*br\s*/?\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<\s*(?:b|strong)\s*>(.*?)<\s*/\s*(?:b|strong)\s*>", r"**\1**", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<\s*(?:i|em)\s*>(.*?)<\s*/\s*(?:i|em)\s*>", r"*\1*", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<\s*code\s*>(.*?)<\s*/\s*code\s*>", r"`\1`", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    # Clean redundant blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _read_text_excerpt(path: str, max_chars: int = 1800) -> str:
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read().strip()
        if len(content) > max_chars:
            return content[:max_chars].rstrip() + "\n...(recortado)"
        return content
    except Exception:
        return ""


class MuseDirectorBridge:
    """Read-only + safe memory directives conversational engine for Meta Muse."""

    DIRECTIVE_COMMANDS = {
        "/intocable": "untouchable",
        "/transferible": "transferable",
        "/vender": "force_sell",
        "/vetar": "blacklist_buy",
        "/objetivo": "target",
        "/nota": "note",
    }

    BLOCKED_EXECUTION_COMMANDS = {
        "/aprobar",
        "/rechazar",
        "/clausular",
        "/snipe",
        "/cancelar_puja",
        "/cancelar",
    }

    SIMULATION_COMMANDS = {
        "/recalcular",
        "/lanzar",
        "/entrenador",
    }

    def __init__(
        self,
        memory: Optional[StrategyMemoryLedger] = None,
        diari_md_path: str = DEFAULT_DIARI_MD,
        sniper_md_path: str = DEFAULT_SNIPER_MD,
        plan_json_path: str = LATEST_PLAN_PATH,
        sniper_json_path: str = PRE_CLOSE_LATEST_PATH,
    ):
        # Instantiate TelegramDirectorBot with empty token so Telegram HTTP API is never touched.
        self._reader = TelegramDirectorBot(token="", allowed_chat_id="")
        if memory is not None:
            self._reader.memory = memory
        self.memory = self._reader.memory
        self.delta_refresher = self._reader.delta_refresher
        self.diari_md_path = diari_md_path
        self.sniper_md_path = sniper_md_path
        self.plan_json_path = plan_json_path
        self.sniper_json_path = sniper_json_path

    def handle_question(self, text: str) -> str:
        """Processes a question or command from Muse and returns clean GitHub Markdown."""
        msg = str(text or "").strip()
        if not msg:
            return self._cmd_ayuda()

        # Strip optional leading mention/prefix (e.g. "/ask ..." or "@muse ...")
        first_line = msg.splitlines()[0].strip()
        parts = msg.split(maxsplit=1)
        cmd = parts[0].lower().split("@")[0]
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/ask", "/pregunta", "/consulta"):
            if not arg:
                return self._cmd_ayuda()
            return self.handle_question(arg)

        if cmd in ("/start", "/ayuda", "/help"):
            return self._cmd_ayuda()

        if cmd in ("/estado", "/status"):
            return html_to_github_markdown(self._reader._cmd_estado())

        if cmd in ("/once", "/xi"):
            return html_to_github_markdown(self._reader._cmd_once())

        if cmd == "/plan":
            return html_to_github_markdown(self._reader._cmd_plan())

        if cmd == "/tesis":
            return html_to_github_markdown(self._reader._cmd_tesis())

        if cmd == "/pendientes":
            md = html_to_github_markdown(self._reader._cmd_pendientes())
            if "Decisiones Pendientes" in md:
                md += (
                    "\n\n> ℹ️ *Este canal es solo de consulta. Para aprobar o rechazar una orden, "
                    "usa el disparo manual de `tactical_pulse.yml` (`approve_decision_id` / `reject_decision_id`).*"
                )
            return md

        if cmd in ("/clausulas", "/clausula"):
            md = html_to_github_markdown(self._reader._cmd_clausulas())
            md = re.sub(r"👉\s*`/clausular[^`]*`", "ℹ️ *Consulta informativa (sin ejecución directa desde Muse)*", md)
            return md

        if cmd in ("/pujas", "/ofertas"):
            md = html_to_github_markdown(self._reader._cmd_pujas())
            md = re.sub(r"👉\s*Cancelar:\s*`/cancelar_puja[^`]*`", "ℹ️ *Consulta de puja activa*", md)
            return md

        if cmd == "/sniper":
            return self._cmd_sniper()

        if cmd == "/resumen":
            return self._cmd_resumen()

        if cmd in self.DIRECTIVE_COMMANDS:
            if not arg:
                return f"⚠️ Uso: `{cmd} <jugador o instrucción>`"
            directive_type = self.DIRECTIVE_COMMANDS[cmd]
            res = self.memory.add_user_directive(directive_type, arg, source="MUSE")
            return f"✅ **Directiva guardada en memoria estratégica (`MUSE`):**\n\n{res}\n\n*Se aplicará en el próximo ciclo del piloto (sin cambios inmediatos en Biwenger).*"

        if cmd in self.SIMULATION_COMMANDS:
            return self._cmd_simular_entrenador()

        if cmd in self.BLOCKED_EXECUTION_COMMANDS:
            return self._cmd_blocked_execution(cmd, arg)

        # Free-form natural language question (STRICTLY read-only: NEVER triggers live Autopilot or shock recovery!)
        return self._handle_natural_question(msg)

    @staticmethod
    def _cmd_ayuda() -> str:
        return (
            "## 🤖 Fantasy Champion v3 — Director Deportivo para Muse\n\n"
            "Puedes preguntarme en **lenguaje natural** (español o catalán) o usar estos comandos:\n\n"
            "### 🔎 Consultas en vivo (solo lectura)\n"
            "- `/estado` — Saldo real, fase de jornada, bloqueo de cláusulas y ofertas recibidas\n"
            "- `/once` — Once titular óptimo MILP actual y `xP` esperados\n"
            "- `/plan` — Resumen del último plan cuantitativo diario\n"
            "- `/tesis` — Valoración de tu plantilla (`HOLD` vs `SELL` y coste de reposición)\n"
            "- `/clausulas` — Oportunidades de cláusula que caben en tu saldo actual\n"
            "- `/pujas` — Pujas salientes activas y margen real disponible\n"
            "- `/pendientes` — Decisiones pendientes de confirmación humana\n"
            "- `/sniper` — Resultado del último disparo de cierre de mercado (06:57)\n"
            "- `/resumen` — Último resumen matinal guardado en `resultats/diari_ultim.md`\n\n"
            "### 📝 Directivas seguras de memoria *(no mueven dinero en el acto)*\n"
            "- `/intocable <jugador>` · `/transferible <jugador>` · `/vender <jugador>`\n"
            "- `/objetivo <jugador>` · `/vetar <jugador>` · `/nota <texto>`\n\n"
            "### 🛡️ Política de seguridad\n"
            "- Este buzón es **solo lectura + directivas de memoria**: nunca ejecuta compras, ventas, cláusulas ni cambios de alineación reales en Biwenger.\n"
            "- `/recalcular` realiza únicamente una **simulación `DRY_RUN`** informativa.\n"
            "- Para ejecuciones reales o aprobar órdenes `SEMI_AUTO`, utiliza el botón manual de **`tactical_pulse.yml`**."
        )

    def _cmd_sniper(self) -> str:
        existing = _read_text_excerpt(self.sniper_md_path, max_chars=4000)
        if existing:
            return existing
        return render_sniper_markdown(self.sniper_json_path)

    def _cmd_resumen(self) -> str:
        existing = _read_text_excerpt(self.diari_md_path, max_chars=4000)
        if existing:
            return existing
        return render_daily_markdown(self.plan_json_path)

    def _cmd_simular_entrenador(self) -> str:
        if not self._reader._ensure_warehouse_hydrated():
            return (
                "⚠️ No se pudo simular el entrenador: el almacén local está vacío y no pudo hidratarse desde Google Sheets."
            )
        from src.tools.strategy_engine.autopilot import AutopilotRunner

        res = AutopilotRunner(mode="DRY_RUN").execute_cycle(
            generate_briefing=False,
            send_notifications=False,
        )
        plan = res.get("plan") or {}
        lu = plan.get("lineup") or {}
        cash = int(res.get("projected_cash", res.get("starting_cash", 0)) or 0)
        solvent = "✅ Solvente" if res.get("is_solvent") else "⚠️ En descubierto"
        bids_cnt = len(plan.get("market_bids") or [])
        sales_cnt = len(plan.get("all_sales") or [])
        return (
            "### 🧪 Simulación del Entrenador (`DRY_RUN` — Sin cambios en Biwenger)\n\n"
            f"- **Once óptimo:** `{lu.get('formation', '4-4-2')}` (**{float(lu.get('expected_points', 0.0)):.1f} xP**)\n"
            f"- **Caja proyectada:** `{cash:,} €` ({solvent})\n"
            f"- **Pujas propuestas:** **{bids_cnt}** | **Ventas propuestas:** **{sales_cnt}**\n\n"
            "> 🛡️ *Este buzón de Muse no modifica Biwenger. Si quieres aplicar estos cambios de verdad, ejecuta `tactical_pulse.yml` desde GitHub Actions.*"
        )

    @staticmethod
    def _cmd_blocked_execution(cmd: str, arg: str) -> str:
        target = f" `{cmd} {arg}`" if arg else f" `{cmd}`"
        return (
            f"### 🛡️ Ejecución bloqueada en el buzón de Muse\n\n"
            f"Has solicitado{target}, que es una **operación con efecto real en Biwenger**.\n\n"
            "Por seguridad, `muse_ask.yml` está configurado exclusivamente para **consultas y directivas de memoria** "
            "(cero movimientos automáticos de dinero, cláusulas o alineación).\n\n"
            "**Cómo ejecutarlo si el mánager lo aprueba:**\n"
            "- Ve a **GitHub Actions → `3. ⚡ Lanzar Agente Rápido (~2 min) y Pulso de Jornada` (`tactical_pulse.yml`) → Run workflow**.\n"
            "- Usa `approve_decision_id` / `reject_decision_id` para órdenes pendientes, o `force_phase` + `autopilot_mode` para lanzar el piloto."
        )

    def _handle_natural_question(self, user_msg: str) -> str:
        """Strictly read-only LLM response grounded in live Biwenger data, memory, and latest summaries."""
        delta = self.delta_refresher.fetch(max_cache_age_seconds=120)
        rules = LeagueRulesEngine.load()
        phase = self._reader._resolve_live_phase(rules)
        mem_brief = self.memory.build_context_brief_for_llm()
        latest = self._reader._load_latest_plan()
        plan_lu = (latest.get("plan") or {}).get("lineup") or {}

        diari_excerpt = _read_text_excerpt(self.diari_md_path, max_chars=1400)
        sniper_excerpt = _read_text_excerpt(self.sniper_md_path, max_chars=1000)

        extra_blocks: List[str] = []
        if diari_excerpt:
            extra_blocks.append(f"Último Resumen Matinal (`resultats/diari_ultim.md`):\n{diari_excerpt}")
        if sniper_excerpt:
            extra_blocks.append(f"Último Resultado Sniper 06:57 (`resultats/sniper_ultim.md`):\n{sniper_excerpt}")
        extra_context = ("\n\n" + "\n\n".join(extra_blocks)) if extra_blocks else ""

        bal = delta.get("balance")
        bal_s = f"{int(bal):,} €" if bal is not None else "N/D"
        avail = delta.get("available_max_bid")
        avail_s = f"{int(avail):,} €" if avail is not None else "N/D"

        prompt = f"""
Consulta enviada por el agente personal Muse en nombre del Mánager ({delta.get('team_name')} en {delta.get('league_name')}):
"{user_msg}"

Estado Real en Vivo ({delta.get('fetched_at')}):
- Saldo actual: {bal_s} | Puja máxima disponible: {avail_s} | Modo Autopilot: {StrategySettings.AUTOPILOT_MODE}
- Fase Jornada J{phase.target_jornada_num}: {phase.phase_name} | Kickoff: {phase.next_kickoff_ts} ({phase.hours_to_kickoff:.1f}h)
- Cláusulas abiertas ({rules.clause_disabled_hours}h): {phase.clauses_open} (Cierre: {phase.clause_lock_ts}) | Parón Internacional: {phase.is_international_break}
- Límite ventas simultáneas mercado: {rules.market_max_user_sales} (Actualmente listados: {len(delta.get('currently_listed_pids') or [])})
- Ofertas recibidas esperando respuesta: {len(delta.get('waiting_offers_by_pid') or {})}
- Pujas salientes activas: {len(delta.get('outgoing_bids') or [])}
- Once MILP actual: {plan_lu.get('formation', 'N/D')} ({plan_lu.get('expected_points', 0)} xP)

{mem_brief}{extra_context}

Instrucciones de respuesta:
- Responde en el mismo idioma de la pregunta (español o catalán), directo, cuantitativo y en Markdown limpio de GitHub (máximo 250 palabras).
- Basa todos los números estrictamente en el contexto anterior; si falta algún dato, dilo con claridad sin inventarlo.
- Recuerda que este canal es solo de consulta: nunca afirmes haber ejecutado una compra, venta, cláusula o cambio de alineación en Biwenger. Si el usuario pregunta por ejecutar algo, indícale que puede lanzarlo manualmente desde `tactical_pulse.yml` o dejar una directiva con `/intocable`, `/vetar`, `/nota`, etc.
"""
        try:
            client = TieredLLMRouter.get_client(tier="daily")
            raw_ans = client.call(
                prompt=prompt,
                system_prompt="Eres el Director Deportivo Cuantitativo (Fantasy Champion v3) respondiendo consultas precisas al agente personal Muse.",
                response_format={},
            )
            ans = str(raw_ans).strip() if raw_ans is not None else ""
            if not ans or ans.lower() in ("none", "null"):
                raise RuntimeError("LLM returned empty response")
            return ans
        except Exception as e:
            return (
                f"### 📊 Estado Rápido *(Modo Offline LLM: `{str(e)[:80]}`)*\n\n"
                f"- **Saldo actual:** `{bal_s}` | **Puja máx. disponible:** `{avail_s}`\n"
                f"- **Fase J{phase.target_jornada_num}:** `{phase.phase_name}` (Kickoff en `{phase.hours_to_kickoff:.1f}h`)\n"
                f"- **Cláusulas abiertas:** `{phase.clauses_open}`\n\n"
                "Usa `/estado`, `/once`, `/tesis`, `/clausulas`, `/sniper` o `/resumen` para consultas detalladas sin LLM."
            )


def render_daily_markdown(plan_json_path: str = LATEST_PLAN_PATH) -> str:
    """Renders `./data/autopilot/daily_plan_latest.json` into a clean Markdown summary for Muse."""
    now_s = _now_madrid_str()
    if not os.path.exists(plan_json_path):
        return (
            "# 📋 Resumen Diario — Fantasy Champion\n\n"
            f"*Actualizado:* `{now_s}`\n\n"
            "Todavía no existe un plan matinal guardado (`daily_plan_latest.json`). "
            "Se generará automáticamente en la próxima ejecución de `daily_market_tracker.yml`."
        )

    try:
        with open(plan_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return f"# 📋 Resumen Diario — Fantasy Champion\n\n⚠️ Error leyendo `{plan_json_path}`: `{e}`"

    team = data.get("team_name") or resolve_active_user_identity().get("team_name", "Mi Equipo")
    league = data.get("league_name") or resolve_active_user_identity().get("league_name", "Liga")
    mode = data.get("mode", StrategySettings.AUTOPILOT_MODE)
    jn = data.get("target_jornada_num", "?")
    phase = (data.get("phase_context") or {}).get("phase_name", "N/D")
    start_cash = int(data.get("starting_cash", 0) or 0)
    proj_cash = int(data.get("projected_cash", start_cash) or 0)
    solvent = "✅ Solvente" if data.get("is_solvent", True) else "⚠️ En descubierto"

    plan = data.get("plan") or {}
    lu = plan.get("lineup") or {}
    formation = lu.get("formation", "N/D")
    xp = float(lu.get("expected_points", 0.0) or 0.0)

    lines = [
        f"# 📋 Resumen Diario — {team} ({league})",
        "",
        f"- **Actualizado:** `{now_s}`",
        f"- **Jornada / Fase:** `J{jn}` · `{phase}` · Modo `{mode}`",
        f"- **Caja inicial:** `{start_cash:,} €` → **Caja proyectada:** `{proj_cash:,} €` ({solvent})",
        f"- **Once Óptimo MILP:** `{formation}` (**{xp:.1f} xP**)",
    ]

    slots = lu.get("slots") or []
    if slots:
        lines.append("")
        lines.append("## ⚽ Alineación Titular")
        for ln in ("GK", "DF", "MF", "FW"):
            pl = [f"{s.get('nombre', '?')} ({float(s.get('xp', 0.0)):.1f})" for s in slots if s.get("linea") == ln]
            if pl:
                lines.append(f"- **{ln}:** " + ", ".join(pl))

    bids = plan.get("market_bids") or []
    sales = plan.get("all_sales") or []
    listings = plan.get("preventive_listings") or []
    clauses = plan.get("clause_snipes") or []

    lines.append("")
    lines.append("## 💸 Movimientos del Plan")
    lines.append(f"- **Pujas de mercado:** {len(bids)}")
    for b in bids[:6]:
        nm = b.get("nombre") or b.get("name") or "?"
        amt = int(b.get("bid_amount") or b.get("amount") or b.get("precio") or 0)
        lines.append(f"  - {nm}: `{amt:,} €`")

    lines.append(f"- **Ventas:** {len(sales)}")
    for s in sales[:6]:
        nm = s.get("nombre") or s.get("name") or "?"
        amt = int(s.get("amount") or s.get("precio") or 0)
        lines.append(f"  - {nm}: `{amt:,} €`")

    if clauses:
        lines.append(f"- **Cláusulas objetivo:** {len(clauses)}")
        for c in clauses[:4]:
            nm = c.get("nombre") or c.get("name") or "?"
            amt = int(c.get("clause_eur") or c.get("amount") or 0)
            lines.append(f"  - {nm}: `{amt:,} €`")

    lines.append(f"- **Escaparate preventivo:** {len(listings)} jugador(es)")

    return "\n".join(lines).strip() + "\n"


def render_sniper_markdown(sniper_json_path: str = PRE_CLOSE_LATEST_PATH) -> str:
    """Renders `./data/autopilot/pre_close_latest.json` into a clean Markdown summary for Muse."""
    now_s = _now_madrid_str()
    if not os.path.exists(sniper_json_path):
        return (
            "# 🎯 Resultado Sniper Cierre de Mercado (06:57)\n\n"
            f"*Actualizado:* `{now_s}`\n\n"
            "No hay ningún disparo registrado todavía (`pre_close_latest.json` no disponible)."
        )

    try:
        with open(sniper_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return f"# 🎯 Resultado Sniper Cierre de Mercado (06:57)\n\n⚠️ Error leyendo `{sniper_json_path}`: `{e}`"

    close_date = data.get("close_date") or "N/D"
    triggered = bool(data.get("triggered"))
    dry_run = bool(data.get("dry_run"))
    bids_placed = int(data.get("bids_placed", 0) or 0)
    evaluated = int(data.get("cartridges_evaluated", 0) or 0)
    live_signal = "LIVE" if data.get("market_has_live_bid_signal") else "BLIND"
    error = data.get("error") or ""
    reason = data.get("reason") or ""

    lines = [
        f"# 🎯 Resultado Sniper Cierre de Mercado ({close_date})",
        "",
        f"- **Actualizado:** `{now_s}`",
        f"- **Disparado:** `{'SÍ' if triggered else 'NO'}` · **Modo:** `{'DRY_RUN' if dry_run else 'LIVE'}` · **Señal rivales:** `{live_signal}`",
        f"- **Pujas colocadas:** **{bids_placed} / {evaluated}**",
    ]
    if reason:
        lines.append(f"- **Motivo:** {reason}")
    if error:
        lines.append(f"- **❌ Error:** `{str(error)[:300]}`")

    outcomes = data.get("outcomes") or []
    if outcomes:
        lines.append("")
        lines.append("## Detalle por jugador")
        for o in outcomes:
            nm = o.get("nombre", "?")
            st = o.get("status", "?")
            amt = int(o.get("executed_amount", 0) or 0)
            rivals = o.get("live_rivals_seen")
            if rivals in (None, ""):
                rivals_s = "sin señal"
            elif str(rivals) == "1":
                rivals_s = "1 rival"
            else:
                rivals_s = f"{rivals} rivales"
            detail = o.get("execution_detail", "")
            lines.append(f"- **{nm}:** `{st}` · `{amt:,} €` ({rivals_s}) — {detail}")

    return "\n".join(lines).strip() + "\n"


def write_latest_answer_file(
    question: str,
    answer_md: str,
    output_path: str = DEFAULT_ULTIM_MD,
    source: str = "issue",
    actor: str = "",
) -> None:
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    now_s = _now_madrid_str()
    q_clean = str(question or "").strip()
    meta_actor = f" · **Autor:** `{actor}`" if actor else ""
    doc = (
        "# 💬 Última Consulta — Muse ↔ Fantasy Champion\n\n"
        f"- **Fecha:** `{now_s}` · **Canal:** `{source}`{meta_actor}\n"
        f"- **Pregunta:** {q_clean}\n\n"
        "---\n\n"
        f"{answer_md.strip()}\n"
    )
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(doc)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fantasy Champion v3 — Muse Agent Bridge & Markdown Exporters")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_ask = sub.add_parser("ask", help="Answer a question or safe command from Muse in GitHub Markdown")
    p_ask.add_argument("--question", default=None, help="Question text (if omitted, reads MUSE_QUESTION env var)")
    p_ask.add_argument("--output-md", default=DEFAULT_ULTIM_MD, help="Repo file to persist latest answer (resultats/ultim.md)")
    p_ask.add_argument("--reply-file", default="", help="Optional file with raw reply body (including anti-loop marker) for Issue comment")
    p_ask.add_argument("--source", default="issue", help="Invocation source label (issue | dispatch | cli)")
    p_ask.add_argument("--actor", default="", help="GitHub actor or user label")
    p_ask.add_argument("--no-write-ultim", action="store_true", help="Skip writing resultats/ultim.md")

    p_daily = sub.add_parser("export-daily", help="Export latest morning plan to resultats/diari_ultim.md")
    p_daily.add_argument("--plan-json", default=LATEST_PLAN_PATH)
    p_daily.add_argument("--output", default=DEFAULT_DIARI_MD)

    p_sniper = sub.add_parser("export-sniper", help="Export latest 06:57 sniper summary to resultats/sniper_ultim.md")
    p_sniper.add_argument("--sniper-json", default=PRE_CLOSE_LATEST_PATH)
    p_sniper.add_argument("--output", default=DEFAULT_SNIPER_MD)

    args = parser.parse_args()

    if args.subcommand == "export-daily":
        md = render_daily_markdown(args.plan_json)
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(md)
        print(f"✅ Exportado resumen diario en {args.output}")
        return

    if args.subcommand == "export-sniper":
        md = render_sniper_markdown(args.sniper_json)
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(md)
        print(f"✅ Exportado resumen sniper en {args.output}")
        return

    question = args.question if args.question is not None else os.environ.get("MUSE_QUESTION", "")
    bridge = MuseDirectorBridge()
    answer_md = bridge.handle_question(question)

    if not args.no_write_ultim and args.output_md:
        write_latest_answer_file(
            question=question,
            answer_md=answer_md,
            output_path=args.output_md,
            source=args.source,
            actor=args.actor,
        )

    if args.reply_file:
        os.makedirs(os.path.dirname(args.reply_file) or ".", exist_ok=True)
        with open(args.reply_file, "w", encoding="utf-8") as f:
            f.write(f"{answer_md.strip()}\n\n{MUSE_BOT_MARKER}\n")

    print("---MUSE_ANSWER_START---")
    print(answer_md)
    print("---MUSE_ANSWER_END---")


if __name__ == "__main__":
    main()
