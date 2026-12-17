"""
Ultra-Light Pre-Market-Close Bid Sniper (`pre_market_close.py`)
===============================================================
Second half of the two-stage "Recámara + Gatillo" bidding architecture:
  1. `MORNING_FULL` (~08:00 Madrid) runs the heavy ML + MILP + AuctionBidModel
     intelligence once and arms target players + conditional bid ladders
     (`0_rivals`, `1_rival`, `2plus_rivals`, `blind`) into `Pujas_Recamara`.
  2. `PRE_MARKET_CLOSE` (triggered ~06:46 Madrid via Cron-job.org) hydrates
     only lightweight memory (`--memory-only`, ~2s), reads the exact Biwenger
     `until` close timestamp, sleeps cleanly until `until - PRE_CLOSE_LEAD_SECONDS`
     (default 180s = 06:57:00), performs a <2s live check (`/market` + `/user` + CDN),
     validates injuries, live balance, `maximumBid`, and rival bid count, and fires
     optimal `Mercado` bids with ~3 min safety margin before 07:00:00.

Default notification policy (`PRE_CLOSE_NOTIFY_CHANNEL=SILENT_ON_OK`):
  - Completely silent when execution succeeds (full audit appears in the 08:00
    Morning Chronicle alongside actual 07:03 auction results).
  - Sends an immediate Telegram + Email alert ONLY if an error occurs.
"""

from __future__ import annotations

import os
import sys
import json
import time
import argparse
import datetime
import traceback
from zoneinfo import ZoneInfo
from typing import Dict, List, Any, Optional, Callable, Set

import pandas as pd
import requests

from src.config import (
    Credentials,
    GeneralSettings,
    GoogleSheetsConfig,
    StrategySettings,
    resolve_active_user_identity,
)
from src.tools.data_extraction.auth import BiwengerAuth
from src.tools.data_extraction.daily_market_tracker import get_headers as get_cdn_headers
from src.tools.data_extraction.fast_delta_refresh import FastDeltaRefresh, API_BASE
from src.tools.data_extraction.warehouse import WAREHOUSE_DB_PATH
from src.tools.strategy_engine.auction_model import AuctionBidModel
from src.tools.strategy_engine.league_rules import LeagueRulesEngine, SETTINGS_CACHE_PATH
from src.tools.strategy_engine.strategy_memory import (
    StrategyMemoryLedger,
    _now_local,
    _resolve_git_version_info,
)
from src.tools.biwenger_actions.market_actions import BiwengerMarketActions
from src.tools.notifications.notifier import NotificationHub


MIN_SECONDS_BEFORE_CLOSE = 30
MAX_SECONDS_PRE_CLOSE_WINDOW = 3900
PRE_CLOSE_LATEST_PATH = "./data/autopilot/pre_close_latest.json"
FIT_CDN_STATUSES = frozenset({"ok", "fit", "available", "warned", ""})


def _madrid_date_from_unix(ts: int) -> str:
    try:
        tz = ZoneInfo(GeneralSettings.TIMEZONE)
        return datetime.datetime.fromtimestamp(int(ts), tz=datetime.timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
    except Exception:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")


def _madrid_time_str(ts: int) -> str:
    try:
        tz = ZoneInfo(GeneralSettings.TIMEZONE)
        return datetime.datetime.fromtimestamp(int(ts), tz=datetime.timezone.utc).astimezone(tz).strftime("%H:%M:%S")
    except Exception:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%H:%M:%S")


class PreMarketCloseSniper:
    """Executes armed Computer ('Mercado') bids minutes before exact Biwenger market close."""

    def __init__(
        self,
        mode: Optional[str] = None,
        db_path: str = WAREHOUSE_DB_PATH,
        dry_run: Optional[bool] = None,
        lead_seconds: Optional[int] = None,
        session_auth: Optional[BiwengerAuth] = None,
        memory_ledger: Optional[StrategyMemoryLedger] = None,
        market_actions: Optional[BiwengerMarketActions] = None,
        live_fetcher: Optional[Callable[[], Dict[str, Any]]] = None,
        until_fetcher: Optional[Callable[[], int]] = None,
        clock_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        raw_mode = (mode or StrategySettings.AUTOPILOT_MODE).upper()
        self.mode = raw_mode if raw_mode in ("DRY_RUN", "SEMI_AUTO", "FULL_AUTO") else "FULL_AUTO"
        self.dry_run = (self.mode == "DRY_RUN" or GeneralSettings.DRY_RUN) if dry_run is None else bool(dry_run)
        self.db_path = db_path
        self.lead_seconds = int(
            lead_seconds if lead_seconds is not None else StrategySettings.PRE_CLOSE_LEAD_SECONDS
        )
        self.lead_seconds = max(35, min(900, self.lead_seconds))
        self.session_auth = session_auth
        self.rules = LeagueRulesEngine.load()
        self.identity = resolve_active_user_identity()
        self.memory = memory_ledger or StrategyMemoryLedger(
            db_path=self.db_path,
            sync_sheets=GoogleSheetsConfig.ENABLED and not self.dry_run,
        )
        self._injected_actions = market_actions
        self._live_fetcher = live_fetcher
        self._until_fetcher = until_fetcher
        self._clock = clock_fn
        self._sleep = sleep_fn

    def _ensure_auth(self) -> Optional[BiwengerAuth]:
        if self.session_auth is not None and getattr(self.session_auth, "session", None) is not None:
            return self.session_auth
        if not (Credentials.BIWENGER_TOKEN or (Credentials.BIWENGER_USERNAME and Credentials.BIWENGER_PASSWORD)):
            return None
        auth = BiwengerAuth(
            email=Credentials.BIWENGER_USERNAME,
            password=Credentials.BIWENGER_PASSWORD,
            token=Credentials.BIWENGER_TOKEN,
        )
        auth.run()
        self.session_auth = auth
        return auth

    def _resolve_ids_and_headers(self, auth: BiwengerAuth) -> tuple[int, int, int, Dict[str, str]]:
        lid = int((auth.player_info.league_id if auth.player_info else 0) or self.identity.get("league_id") or 0)
        uid = int((auth.player_info.team_id if auth.player_info else 0) or self.identity.get("team_id") or 0)
        score_id = int(self.identity.get("score_id") or self.rules.score_id or 5)
        hdrs = {
            "Authorization": f"Bearer {auth.token}",
            "X-League": str(lid),
            "X-User": str(uid),
            "Accept": "application/json",
        }
        return lid, uid, score_id, hdrs

    def _fetch_live_until_ts(self) -> int:
        """1-call read-only check of the earliest upcoming Computer `until` timestamp."""
        if self._until_fetcher is not None:
            return int(self._until_fetcher() or 0)
        auth = self._ensure_auth()
        if not auth or not auth.session:
            return 0
        _, _, _, hdrs = self._resolve_ids_and_headers(auth)
        r = auth.session.get(f"{API_BASE}/market", headers=hdrs, timeout=12)
        if r.status_code != 200:
            return 0
        now_u = int(self._clock())
        sales = (r.json().get("data", {}) or {}).get("sales") or []
        comp_untils = [
            int(s.get("until") or 0)
            for s in sales
            if isinstance(s, dict) and s.get("user") is None and int(s.get("until") or 0) > now_u
        ]
        return min(comp_untils) if comp_untils else 0

    def _fetch_live_bid_count_for_sale(
        self,
        session: requests.Session,
        hdrs: Dict[str, str],
        player_id: int,
        seller_user_id: Optional[int] = None,
    ) -> Optional[int]:
        """
        Queries Biwenger's official read-only `POST /api/v2/market/bids` endpoint
        (verified from Biwenger web `app.js::getPlayerBids`) returning the exact integer
        count of active bids on a market player. ONLY called when `rules.can_view_bid_count_free`
        is True (0 credits in Premium/Ultra leagues).
        """
        body: Dict[str, Any] = {"player": int(player_id)}
        if seller_user_id:
            body["user"] = int(seller_user_id)
        req_hdrs = dict(hdrs)
        req_hdrs["Content-Type"] = "application/json"
        try:
            r = session.post(f"{API_BASE}/market/bids", headers=req_hdrs, json=body, timeout=8)
            if r.status_code != 200:
                return None
            payload = r.json()
            data = payload.get("data")
            if isinstance(data, bool):
                return None
            if isinstance(data, (int, float)):
                return max(0, int(data))
            if isinstance(data, list):
                return len(data)
        except Exception as e_bid:
            print(f"⚠️ Error consultando POST /api/v2/market/bids para pid={player_id}: {e_bid}")
        return None

    def _hydrate_live_league_rules(self, session: requests.Session, hdrs: Dict[str, str], league_id: int) -> None:
        """
        Hydrates live league rules (`league_type`, `market_show_bids`, `can_view_bid_count_free`)
        via 1 lightweight `GET /api/v2/league/{id}` call when `live_league_settings.json` is missing
        (e.g., clean GitHub Actions runner running `--memory-only --no-api`).
        """
        if league_id <= 0:
            return
        cache_missing = not os.path.exists(SETTINGS_CACHE_PATH)
        if not cache_missing and int(getattr(self.rules, "league_id", 0) or 0) > 0:
            return
        try:
            r_lg = session.get(
                f"{API_BASE}/league/{int(league_id)}?fields=id,name,type,scoreID,settings",
                headers=hdrs,
                timeout=10,
            )
            if r_lg.status_code == 200:
                lg_data = r_lg.json().get("data", {}) or {}
                if lg_data:
                    self.rules = LeagueRulesEngine.from_api_payload(lg_data)
                    try:
                        self.rules.save_cache(lg_data, SETTINGS_CACHE_PATH)
                    except Exception:
                        pass
                    print(
                        f"🛡️ Reglas de liga hidratadas en vivo: {self.rules.league_name} "
                        f"(type={self.rules.league_type}, marketShowBids={self.rules.market_show_bids}, "
                        f"can_view_bid_count_free={self.rules.can_view_bid_count_free})"
                    )
        except Exception as e_lg:
            print(f"⚠️ Aviso hidratando /league/{league_id} en PRE_MARKET_CLOSE: {e_lg}")

    def _fetch_ultra_light_live_snapshot(self, target_pids: Optional[Set[int]] = None) -> Dict[str, Any]:
        """
        Executes 2 authenticated API calls + 1 public CDN call (+ 1-time `/league` if cache missing in CI
        + up to N<=5 read-only `POST /api/v2/market/bids` calls for armed cartridges in Premium/Ultra leagues, 0 credits)
        right before firing (~1.2-2.0s total):
          1. GET /api/v2/market -> live Computer sales, `until_ts`, `status.balance`, `status.maximumBid`
          2. GET /api/v2/user?fields=balance,players(id),offers -> live squad size, owned IDs, outgoing bids
          3. POST /api/v2/market/bids {"player": pid} -> exact live rival bid count for armed cartridges
          4. GET cf.biwenger.com/.../data -> live injury/suspension status for all LaLiga players
        """
        if self._live_fetcher is not None:
            return self._live_fetcher()

        t0 = self._clock()
        auth = self._ensure_auth()
        if not auth or not auth.session:
            raise RuntimeError("No se pudo autenticar contra la API de Biwenger en PRE_MARKET_CLOSE.")

        lid, uid, score_id, hdrs = self._resolve_ids_and_headers(auth)
        now_u = int(self._clock())

        # 0. Ensure official league rules (`type=premium/ultra`, `marketShowBids`) are hydrated on clean CI runners!
        self._hydrate_live_league_rules(auth.session, hdrs, lid)

        # 1. /api/v2/market
        r_mkt = auth.session.get(f"{API_BASE}/market", headers=hdrs, timeout=12)
        if r_mkt.status_code != 200:
            raise RuntimeError(f"GET /api/v2/market devolvió HTTP {r_mkt.status_code}: {r_mkt.text[:200]}")
        m_data = r_mkt.json().get("data", {}) or {}
        m_status = m_data.get("status") if isinstance(m_data.get("status"), dict) else {}

        # 2. /api/v2/user (minimal fields — FAIL FAST if HTTP != 200, NEVER proceed with squad_size=0!)
        r_usr = auth.session.get(
            f"{API_BASE}/user?fields=balance,players(id),offers",
            headers=hdrs,
            timeout=12,
        )
        if r_usr.status_code != 200:
            raise RuntimeError(f"GET /api/v2/user devolvió HTTP {r_usr.status_code}: {r_usr.text[:200]}")
        u_data = r_usr.json().get("data", {}) or {}

        # 3. Public CDN for live injury/suspension guard (0 user API quota, ~0.1s)
        cdn_status_by_pid: Dict[int, str] = {}
        try:
            cdn_url = f"https://cf.biwenger.com/api/v2/competitions/la-liga/data?lang=es&score={score_id}"
            r_cdn = requests.get(cdn_url, headers=get_cdn_headers(), timeout=12)
            if r_cdn.status_code == 200:
                for pid_s, p_obj in ((r_cdn.json().get("data", {}) or {}).get("players") or {}).items():
                    if str(pid_s).isdigit() and isinstance(p_obj, dict):
                        cdn_status_by_pid[int(pid_s)] = str(p_obj.get("status") or "ok").strip().lower()
        except Exception as e_cdn:
            print(f"⚠️ PreMarketClose CDN warning (continuando con último estado conocido): {e_cdn}")

        owned_pids: Set[int] = set()
        for p in (u_data.get("players") or []):
            pid_p = int((p.get("id") if isinstance(p, dict) else p) or 0)
            if pid_p > 0:
                owned_pids.add(pid_p)

        own_comp_bid_pids: Set[int] = set()
        committed_bids_eur = 0
        for off in (u_data.get("offers") or []):
            if not isinstance(off, dict):
                continue
            if str(off.get("status", "")).lower() != "waiting":
                continue
            if off.get("type") not in ("purchase", "clause"):
                continue
            frm = off.get("from")
            frm_id = int(frm.get("id", 0) or 0) if isinstance(frm, dict) else int(frm or 0)
            if frm_id != uid:
                continue
            committed_bids_eur += int(off.get("amount") or 0)
            to_obj = off.get("to")
            to_id = int(to_obj.get("id", 0) or 0) if isinstance(to_obj, dict) else int(to_obj or 0)
            if to_id == 0:
                req = off.get("requestedPlayers") or []
                if req:
                    first = req[0]
                    rpid = int((first.get("id") if isinstance(first, dict) else first) or 0)
                    if rpid > 0:
                        own_comp_bid_pids.add(rpid)

        comp_sales_by_pid: Dict[int, Dict[str, Any]] = {}
        comp_untils: List[int] = []
        has_live_bid_signal = False
        query_live_bids = bool(StrategySettings.LIVE_BID_COUNT_ENABLED and self.rules.can_view_bid_count_free)
        armed_set = {int(p) for p in (target_pids or set()) if int(p) > 0}

        for sale in (m_data.get("sales") or []):
            if not isinstance(sale, dict):
                continue
            if sale.get("user") is not None:
                continue  # Rival listing, not Computer auction
            p_obj = sale.get("player") or {}
            pid = int((p_obj.get("id") if isinstance(p_obj, dict) else p_obj) or 0)
            if pid <= 0:
                continue
            u_ts = int(sale.get("until") or 0)
            if u_ts > now_u:
                comp_untils.append(u_ts)
            raw_b = FastDeltaRefresh.extract_sale_bid_count(sale)
            bid_count_failed = False
            if raw_b is None and query_live_bids and (not armed_set or pid in armed_set):
                raw_b = self._fetch_live_bid_count_for_sale(auth.session, hdrs, pid)
                if raw_b is None:
                    bid_count_failed = True
            if raw_b is not None:
                has_live_bid_signal = True
            comp_sales_by_pid[pid] = {
                "player_id": pid,
                "ask_price": int(sale.get("price") or 0),
                "until_ts": u_ts,
                "raw_bid_count": raw_b,
                "bid_count_failed": bid_count_failed,
            }

        live_balance = float(
            u_data["balance"]
            if u_data.get("balance") is not None
            else (m_status.get("balance") if m_status.get("balance") is not None else 0.0)
        )
        # Biwenger's `/api/v2/market` `status.maximumBid` already reflects active committed bids!
        live_max_bid = float(
            m_status["maximumBid"]
            if m_status.get("maximumBid") is not None
            else max(0.0, live_balance - committed_bids_eur)
        )

        return {
            "league_id": lid,
            "user_id": uid,
            "balance": live_balance,
            "available_max_bid": max(0.0, live_max_bid),
            "committed_bids_eur": committed_bids_eur,
            "owned_pids": owned_pids,
            "squad_size": len(owned_pids),
            "own_comp_bid_pids": own_comp_bid_pids,
            "comp_sales_by_pid": comp_sales_by_pid,
            "market_close_ts": min(comp_untils) if comp_untils else 0,
            "market_has_live_bid_signal": has_live_bid_signal,
            "cdn_status_by_pid": cdn_status_by_pid,
            "elapsed_sec": round(self._clock() - t0, 2),
        }

    @staticmethod
    def _resolve_contested_floor_bid(cartridge: Dict[str, Any], riv_lbl: str) -> int:
        """
        Resolves the prudent Pass-2 'free-option' floor bid for a contested cartridge (`1` or `2+` rivals)
        whose primary Pass-1 rung was 0 (`SKIP`):
          1. Uses explicit `context.contested_floor_bids[riv_lbl]` (or top-level `floor_bid_*`) when present.
          2. Falls back deterministically to `AuctionBidModel._compute_contested_floor_bids(...)` for
             cartridges already staged in `Pujas_Recamara` before `contested_floor_bids` was persisted.
        """
        if riv_lbl not in ("1", "2+"):
            return 0
        c_ctx = cartridge.get("context") if isinstance(cartridge.get("context"), dict) else {}
        floors_map = c_ctx.get("contested_floor_bids")
        if isinstance(floors_map, dict) and riv_lbl in floors_map:
            return max(0, int(floors_map.get(riv_lbl) or 0))
        top_key = "floor_bid_1_rival" if riv_lbl == "1" else "floor_bid_2plus_rivals"
        if top_key in cartridge and cartridge.get(top_key) is not None:
            return max(0, int(cartridge.get(top_key) or 0))

        floor_1, floor_2p = AuctionBidModel._compute_contested_floor_bids(
            player_id=int(cartridge.get("player_id") or 0),
            market_price=float(cartridge.get("market_price") or 0.0),
            asking_price=float(cartridge.get("ask_price") or cartridge.get("market_price") or 0.0),
            efr_72h=float(cartridge.get("efr_72h") or 0.0),
            intrinsic_value=float(cartridge.get("intrinsic_value") or 0.0),
            regime_0=str(cartridge.get("regime") or ""),
            bid_0=int(cartridge.get("bid_0_rivals") or 0),
            bid_1=int(cartridge.get("bid_1_rival") or 0),
            bid_2p=int(cartridge.get("bid_2plus_rivals") or 0),
        )
        return int(floor_1 if riv_lbl == "1" else floor_2p)

    def _build_market_actions(self, league_id: int, user_id: int) -> BiwengerMarketActions:
        if self._injected_actions is not None:
            return self._injected_actions
        sess = self.session_auth.session if (self.session_auth and hasattr(self.session_auth, "session")) else None
        return BiwengerMarketActions(
            session=sess,
            league_id=league_id or None,
            user_id=user_id or None,
            dry_run=self.dry_run,
        )

    def _wait_until_target_window(self, until_ts: int, force: bool, skip_sleep: bool) -> Optional[str]:
        """
        Validates market-close timing and sleeps adaptively until `until_ts - lead_seconds`.
        Returns an abort reason string if outside safe window, else None.
        """
        if until_ts <= 0:
            return None if force else "NO_CLOSE_TIMESTAMP"

        now_u = self._clock()
        sec_to_close = until_ts - now_u
        if sec_to_close <= MIN_SECONDS_BEFORE_CLOSE and not force:
            return f"MISSED_CLOSE_WINDOW ({sec_to_close:.0f}s <= {MIN_SECONDS_BEFORE_CLOSE}s)"
        if sec_to_close > MAX_SECONDS_PRE_CLOSE_WINDOW and not force:
            return f"OUTSIDE_PRE_CLOSE_WINDOW ({sec_to_close / 60.0:.1f}m > {MAX_SECONDS_PRE_CLOSE_WINDOW // 60}m)"

        if skip_sleep:
            return None

        wait_sec = sec_to_close - float(self.lead_seconds)
        if wait_sec > 0:
            if wait_sec > MAX_SECONDS_PRE_CLOSE_WINDOW:
                return f"WAIT_TOO_LONG ({wait_sec / 60.0:.1f}m)"
            target_str = _madrid_time_str(until_ts - self.lead_seconds)
            close_str = _madrid_time_str(until_ts)
            print(
                f"⏳ Recámara armada. Cierre exacto: {close_str} Madrid -> "
                f"esperando {wait_sec:.0f}s hasta {target_str} (margen {self.lead_seconds}s)..."
            )
            while True:
                rem = (until_ts - float(self.lead_seconds)) - self._clock()
                if rem <= 0:
                    break
                chunk = min(15.0, rem)
                self._sleep(chunk)
        return None

    def _handle_critical_abort(
        self,
        abort_reason: str,
        event_key: str,
        target_close_date: str,
        until_ts: int,
        cartridges: List[Dict[str, Any]],
        notify: bool,
    ) -> Dict[str, Any]:
        """Logs critical sniper aborts to Bitacora_Agente + Pujas_Recamara and dispatches immediate error alerts."""
        outcomes: List[Dict[str, Any]] = []
        for c in cartridges:
            outcomes.append({
                "stage_id": str(c.get("stage_id") or ""),
                "player_id": int(c.get("player_id") or 0),
                "nombre": str(c.get("nombre") or f"ID {c.get('player_id')}"),
                "status": "EXPIRED",
                "live_rivals_seen": "",
                "executed_amount": 0,
                "execution_detail": f"Sniper abortado: {abort_reason}",
            })
        if not self.dry_run:
            try:
                # Only mark cartridges EXPIRED once the scheduled close timestamp has actually passed (or is missing);
                # if aborted inside the 30s safety margin before close, keep DB rows intact while still alerting/failing.
                close_already_passed = (until_ts <= 0) or (self._clock() >= float(until_ts))
                if outcomes and close_already_passed and abort_reason.startswith(("MISSED_CLOSE_WINDOW", "NO_CLOSE_TIMESTAMP")):
                    self.memory.update_staged_bids_batch(outcomes)
            except Exception as e_up:
                print(f"⚠️ No se pudo actualizar Pujas_Recamara tras aborto crítico: {e_up}")
            try:
                now_dt = _now_local()
                ts_key = now_dt.strftime("%Y%m%dT%H%M%S")
                sha, _, _ = _resolve_git_version_info()
                self.memory.record_agent_activity_batch([
                    {
                        "log_id": f"{ts_key}_ABORT_PRE_MARKET_CLOSE",
                        "fecha_hora": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "jornada": 0,
                        "fase": "PRE_MARKET_CLOSE",
                        "tipo_evento": "SNIPER_ABORTED",
                        "jugador": ", ".join(o["nombre"] for o in outcomes[:4]),
                        "player_id": 0,
                        "importe_eur": 0,
                        "estado": "ERROR",
                        "detalle": f"Cierre={target_close_date} | Cartuchos={len(outcomes)} | Motivo={abort_reason}",
                        "version_codigo": f"{sha} | {StrategySettings.ACTIVE_ARCHETYPE} | {self.mode}",
                    }
                ])
            except Exception as e_log:
                print(f"⚠️ No se pudo registrar SNIPER_ABORTED en Bitacora_Agente: {e_log}")

        summary: Dict[str, Any] = {
            "triggered": False,
            "critical_abort": True,
            "reason": abort_reason,
            "error": f"Sniper 06:57 abortado ({abort_reason}) con {len(outcomes)} puja(s) armadas para {target_close_date}",
            "event_key": event_key,
            "close_date": target_close_date,
            "until_ts": until_ts,
            "dry_run": self.dry_run,
            "outcomes": outcomes,
        }
        if notify:
            try:
                summary["notifications"] = NotificationHub().dispatch_pre_close_report(summary)
            except Exception as e_nt:
                print(f"⚠️ No se pudo enviar alerta de aborto crítico del sniper: {e_nt}")
        return summary

    def execute(
        self,
        close_date: Optional[str] = None,
        force: bool = False,
        skip_sleep: bool = False,
        notify: bool = True,
    ) -> Dict[str, Any]:
        """Runs the complete ultra-light pre-close sniper cycle."""
        now_u = int(self._clock())
        # Pass expire_past=False so arriving late past 07:00 triggers explicit MISSED_CLOSE_WINDOW critical abort + alerts!
        armed_all = self.memory.get_armed_pre_close_bids(close_date=close_date, now_unix=now_u, expire_past=False)
        if not armed_all:
            print("💤 Recámara vacía: 0 pujas ARMED pendientes. Salida limpia con 0 llamadas API.")
            return {
                "triggered": False,
                "reason": "NO_ARMED_BIDS",
                "dry_run": self.dry_run,
                "outcomes": [],
            }

        target_close_date = close_date or str(armed_all[0].get("close_date") or _madrid_date_from_unix(now_u))
        cartridges = [c for c in armed_all if str(c.get("close_date") or "") == target_close_date]
        cartridges.sort(key=lambda c: int(c.get("priority_rank") or 999))

        event_key = f"{target_close_date}_PRE_MARKET_CLOSE"
        if not force and not self.dry_run and self.memory.has_round_event_fired(event_key):
            print(f"✅ {event_key} ya ejecutado hoy. Salida idempotente con 0 llamadas API.")
            return {
                "triggered": False,
                "reason": "ALREADY_DONE",
                "event_key": event_key,
                "close_date": target_close_date,
                "dry_run": self.dry_run,
                "outcomes": [],
            }

        # Check mode permission (respect SEMI_AUTO toggle)
        can_bid = (
            self.mode == "FULL_AUTO"
            or (self.mode == "SEMI_AUTO" and StrategySettings.AUTONOMOUS_BIDS_IN_SEMI_AUTO)
            or self.dry_run
        )
        if not can_bid:
            return self._handle_critical_abort(
                abort_reason="BIDS_DISABLED_IN_MODE",
                event_key=event_key,
                target_close_date=target_close_date,
                until_ts=0,
                cartridges=cartridges,
                notify=notify,
            )

        # Pre-flight `until_ts` resolution & precision wait.
        # CRITICAL: Check staged `until_ts` FIRST so arriving right after 07:00:00 never gets
        # silently misclassified as OUTSIDE_PRE_CLOSE_WINDOW against tomorrow's new market!
        staged_untils = [int(c.get("until_ts") or 0) for c in cartridges if int(c.get("until_ts") or 0) > 0]
        staged_min_until = min(staged_untils) if staged_untils else 0
        if staged_min_until > 0 and (staged_min_until - self._clock()) <= MIN_SECONDS_BEFORE_CLOSE and not force:
            missed_reason = f"MISSED_CLOSE_WINDOW ({staged_min_until - self._clock():.0f}s <= {MIN_SECONDS_BEFORE_CLOSE}s)"
            print(f"❌ Sniper llegó tarde al cierre programado: {missed_reason}")
            return self._handle_critical_abort(
                abort_reason=missed_reason,
                event_key=event_key,
                target_close_date=target_close_date,
                until_ts=staged_min_until,
                cartridges=cartridges,
                notify=notify,
            )

        until_ts = 0
        try:
            until_ts = self._fetch_live_until_ts()
        except Exception as e_u:
            print(f"⚠️ Aviso leyendo `until` en pre-flight ({e_u}); usando until de recámara.")
        if staged_min_until > 0 and until_ts > staged_min_until + 3600:
            # Live market already rolled over to tomorrow; honor today's staged timestamp so abort is detected cleanly.
            until_ts = staged_min_until
        if until_ts <= 0 and staged_min_until > 0:
            until_ts = staged_min_until

        abort_reason = self._wait_until_target_window(until_ts=until_ts, force=force, skip_sleep=skip_sleep)
        if abort_reason:
            is_benign_early = abort_reason.startswith("OUTSIDE_PRE_CLOSE_WINDOW") or abort_reason.startswith("WAIT_TOO_LONG")
            if is_benign_early:
                print(f"⏭️ Sniper fuera de ventana temprana ({abort_reason}); salida limpia.")
                return {
                    "triggered": False,
                    "critical_abort": False,
                    "reason": abort_reason,
                    "event_key": event_key,
                    "close_date": target_close_date,
                    "until_ts": until_ts,
                    "dry_run": self.dry_run,
                    "outcomes": [],
                }
            print(f"❌ Sniper abortado críticamente: {abort_reason}")
            return self._handle_critical_abort(
                abort_reason=abort_reason,
                event_key=event_key,
                target_close_date=target_close_date,
                until_ts=until_ts,
                cartridges=cartridges,
                notify=notify,
            )

        # Live ultra-light check right at T - lead_seconds (~06:57:00)
        armed_target_pids = {int(c.get("player_id") or 0) for c in cartridges if int(c.get("player_id") or 0) > 0}
        snap = self._fetch_ultra_light_live_snapshot(target_pids=armed_target_pids)
        live_close_ts = int(snap.get("market_close_ts") or until_ts or 0)
        if staged_min_until > 0 and live_close_ts > staged_min_until + 3600 and not force:
            live_close_ts = staged_min_until
        if live_close_ts > 0 and (live_close_ts - self._clock()) <= 15 and not force:
            print("❌ Cierre inminente (<15s) tras fetch en vivo; abortando para no pujar al mercado siguiente.")
            return self._handle_critical_abort(
                abort_reason="MISSED_CLOSE_WINDOW_POST_FETCH",
                event_key=event_key,
                target_close_date=target_close_date,
                until_ts=live_close_ts,
                cartridges=cartridges,
                notify=notify,
            )

        cartridges_catalog = pd.DataFrame(
            [
                {"player_id": int(c.get("player_id") or 0), "nombre": str(c.get("nombre") or "")}
                for c in cartridges
                if int(c.get("player_id") or 0) > 0
            ]
        )
        directives = self.memory.resolve_active_directives(catalog_df=cartridges_catalog if not cartridges_catalog.empty else None)
        blacklisted_ids: Set[int] = set(directives.get("blacklist_buy_ids") or set())

        ctx0 = cartridges[0].get("context") if isinstance(cartridges[0].get("context"), dict) else {}
        is_ko_at_settle = bool(ctx0.get("is_kickoff_day_at_settlement", False))
        safe_debt_cap = float(ctx0.get("safe_debt_cap", 0.0) or 0.0)
        reserve_buf = float(ctx0.get("reserve_buf", 0.0) or 0.0)
        max_bids_allowed = int(ctx0.get("max_bids_allowed", 5) or 5)
        team_max_size = int(ctx0.get("team_max_size", self.rules.team_max_size) or self.rules.team_max_size)

        # Conservative pending round bonus: ONLY count if NOT kickoff day and expected payout is still strictly in the future
        eff_settle_pending_bonus = 0.0
        raw_settle_pb = max(0.0, float(ctx0.get("pending_round_bonus_eur") or 0.0))
        if not is_ko_at_settle and raw_settle_pb > 0:
            pb_payout_s = str(ctx0.get("pending_bonus_expected_payout_ts") or "").strip()
            if pb_payout_s:
                try:
                    pb_dt = pd.Timestamp(pb_payout_s)
                    now_mad = pd.Timestamp(self._clock(), unit="s", tz="UTC").tz_convert("Europe/Madrid").tz_localize(None)
                    if now_mad < pb_dt:
                        eff_settle_pending_bonus = raw_settle_pb
                except Exception:
                    eff_settle_pending_bonus = 0.0
            else:
                eff_settle_pending_bonus = raw_settle_pb

        live_balance = float(snap.get("balance") or 0.0)
        live_max_bid = float(snap.get("available_max_bid") or 0.0)
        live_committed = max(0.0, float(snap.get("committed_bids_eur") or 0.0))
        owned_pids: Set[int] = set(snap.get("owned_pids") or set())
        squad_size = int(snap.get("squad_size") or len(owned_pids))
        own_comp_bid_pids: Set[int] = set(snap.get("own_comp_bid_pids") or set())
        comp_sales: Dict[int, Dict[str, Any]] = dict(snap.get("comp_sales_by_pid") or {})
        cdn_status: Dict[int, str] = dict(snap.get("cdn_status_by_pid") or {})

        if is_ko_at_settle:
            remaining_safe_budget = max(0.0, live_balance - live_committed - reserve_buf)
        else:
            remaining_safe_budget = max(
                0.0,
                min(live_max_bid, live_balance - live_committed + eff_settle_pending_bonus + safe_debt_cap - reserve_buf),
            )
        remaining_api_max_bid = max(0.0, live_max_bid)
        remaining_slots = max(0, team_max_size - squad_size)
        live_bid_enabled = bool(StrategySettings.LIVE_BID_COUNT_ENABLED)
        live_rivals_signal_active = bool(snap.get("market_has_live_bid_signal", False))

        market_actions = self._build_market_actions(
            league_id=int(snap.get("league_id") or 0),
            user_id=int(snap.get("user_id") or 0),
        )

        outcomes_by_idx: Dict[int, Dict[str, Any]] = {}
        deferred_floor_queue: List[Dict[str, Any]] = []
        contested_floor_enabled = bool(StrategySettings.PRE_CLOSE_CONTESTED_FLOOR_ENABLED)
        bids_placed = 0
        pass2_bids_placed = 0

        def _record_at(
            idx_k: int,
            sid_s: str,
            pid_i: int,
            nom_s: str,
            status_s: str,
            riv_s: str,
            amt_i: int,
            detail_s: str,
        ) -> None:
            outcomes_by_idx[idx_k] = {
                "stage_id": sid_s,
                "player_id": pid_i,
                "nombre": nom_s,
                "status": status_s,
                "live_rivals_seen": riv_s,
                "executed_amount": int(amt_i),
                "execution_detail": detail_s,
            }

        # PASS 1: High-conviction / uncontested / competitive primary & backup rungs (strict priority order)
        for c_idx, c in enumerate(cartridges):
            sid = str(c.get("stage_id") or "")
            pid = int(c.get("player_id") or 0)
            nombre = str(c.get("nombre") or f"ID {pid}")
            bid_0 = int(c.get("bid_0_rivals") or 0)
            bid_1 = int(c.get("bid_1_rival") or 0)
            bid_2p = int(c.get("bid_2plus_rivals") or 0)
            bid_blind = int(c.get("bid_blind") or 0)
            c_ctx = c.get("context") if isinstance(c.get("context"), dict) else {}
            win_probs = c_ctx.get("win_probs") if isinstance(c_ctx.get("win_probs"), dict) else {}

            def _record(status_s: str, riv_lbl: str, amt_i: int, detail_s: str) -> None:
                _record_at(c_idx, sid, pid, nombre, status_s, riv_lbl, amt_i, detail_s)

            if bids_placed >= max_bids_allowed:
                _record("SKIPPED_MAX_BIDS", "", 0, f"Tope de {max_bids_allowed} pujas alcanzado (reserva no necesaria)")
                continue
            if remaining_slots <= 0:
                _record("ABORTED_SQUAD_FULL", "", 0, f"Plantilla llena ({squad_size}/{team_max_size})")
                continue
            if pid in blacklisted_ids:
                _record("CANCELLED_BY_USER", "", 0, "En lista negra del usuario")
                continue
            if pid in owned_pids:
                _record("ABORTED_OWNED", "", 0, "Jugador ya pertenece a nuestra plantilla")
                continue
            if pid in own_comp_bid_pids:
                _record("SKIPPED_DUPLICATE_BID", "", 0, "Ya existe una puja saliente activa en Mercado")
                continue

            sale_info = comp_sales.get(pid)
            if sale_info is None:
                _record("ABORTED_NOT_ON_MARKET", "", 0, "Ya no está en venta en Mercado")
                continue

            # Guard against bidding into tomorrow's newly refreshed market if somehow misaligned
            sale_until = int(sale_info.get("until_ts") or 0)
            if sale_until > 0 and live_close_ts > 0 and (sale_until - live_close_ts) > 7200 and not force:
                _record("ABORTED_NEXT_DAY_MARKET", "", 0, "Listado corresponde a cierre posterior")
                continue

            # Live CDN injury/suspension guard
            live_st = str(cdn_status.get(pid, "ok") or "ok").strip().lower()
            if live_st not in FIT_CDN_STATUSES:
                _record("ABORTED_INJURED", "", 0, f"Estado físico en CDN: {live_st}")
                continue

            # Select conditional bid rung (uses live count when observed or sparse-key signaled, else clean BLIND fallback)
            raw_b = sale_info.get("raw_bid_count")
            has_mkt_signal = bool(snap.get("market_has_live_bid_signal", False))
            use_live_rung = (
                live_bid_enabled
                and not bool(sale_info.get("bid_count_failed", False))
                and (raw_b is not None or has_mkt_signal)
            )
            if use_live_rung:
                rivals_cnt = max(0, int(raw_b or 0) - (1 if pid in own_comp_bid_pids else 0))
                if rivals_cnt == 0:
                    target_amt = bid_0
                    riv_lbl = "0"
                    wp_est = float(win_probs.get("0", 0.90) or 0.90)
                elif rivals_cnt == 1:
                    target_amt = bid_1
                    riv_lbl = "1"
                    wp_est = float(win_probs.get("1", 0.55) or 0.55)
                else:
                    target_amt = bid_2p
                    riv_lbl = "2+"
                    wp_est = float(win_probs.get("2+", 0.45) or 0.45)
            else:
                target_amt = bid_blind
                riv_lbl = "BLIND"
                wp_est = float(win_probs.get("blind", 0.65) or 0.65)

            if target_amt <= 0:
                if riv_lbl in ("1", "2+"):
                    floor_amt = self._resolve_contested_floor_bid(c, riv_lbl) if contested_floor_enabled else 0
                    if floor_amt > 0:
                        deferred_floor_queue.append({
                            "c_idx": c_idx,
                            "stage_id": sid,
                            "player_id": pid,
                            "nombre": nombre,
                            "regime": str(c.get("regime") or ""),
                            "priority_rank": int(c.get("priority_rank") or (c_idx + 1)),
                            "riv_lbl": riv_lbl,
                            "floor_amt": floor_amt,
                            "sale_info": sale_info,
                        })
                        continue
                    _record("SKIPPED_CONTESTED", riv_lbl, 0, f"Descartado al detectar {riv_lbl} rival(es) sin margen")
                else:
                    _record("SKIPPED_NO_EDGE", riv_lbl, 0, "Importe condicional = 0 €")
                continue

            live_ask = int(sale_info.get("ask_price") or 0)
            if live_ask > 0 and target_amt < live_ask:
                if live_ask <= int(target_amt * 1.015):
                    target_amt = live_ask
                else:
                    _record("ABORTED_PRICE_MOVED", riv_lbl, 0, f"Ask vivo ({live_ask:,}€) supera puja ({target_amt:,}€)")
                    continue

            # Strict live solvency & budget guard
            if is_ko_at_settle and live_balance < 0:
                _record("ABORTED_SOLVENCY", riv_lbl, 0, f"Día de jornada con saldo negativo ({int(live_balance):,}€)")
                continue
            if target_amt > remaining_api_max_bid or target_amt > remaining_safe_budget:
                _record(
                    "ABORTED_BUDGET",
                    riv_lbl,
                    0,
                    f"Puja {target_amt:,}€ supera presupuesto vivo (seguro={int(remaining_safe_budget):,}€, maxBid={int(remaining_api_max_bid):,}€)",
                )
                continue

            # Execute Pass-1 bid!
            try:
                res = market_actions.place_bid(player_id=pid, amount=target_amt, seller_user_id=None)
                res_st = str((res or {}).get("status") or "OK").strip().upper() if isinstance(res, dict) else "OK"
                if res_st not in ("OK", "EXECUTED", "EXECUTED_LIVE", "DRY_RUN", "DRY_RUN_SIMULATED"):
                    _record("ERROR", riv_lbl, 0, f"{res_st}: {str((res or {}).get('detail', ''))[:160]}")
                    continue

                bids_placed += 1
                remaining_api_max_bid = max(0.0, remaining_api_max_bid - float(target_amt))
                reserve_w = 1.0 if is_ko_at_settle else max(0.68, wp_est)
                remaining_safe_budget = max(0.0, remaining_safe_budget - float(target_amt) * reserve_w)
                remaining_slots = max(0, remaining_slots - 1)
                own_comp_bid_pids.add(pid)

                saving = (bid_blind - target_amt) if (bid_blind > 0 and riv_lbl == "0") else 0
                sav_txt = f" (ahorro {saving:+,}€ vs ciegas)" if saving > 0 else ""
                final_st = "DRY_RUN_SIMULATED" if self.dry_run else "EXECUTED"
                _record(final_st, riv_lbl, target_amt, f"Escalón {riv_lbl} -> {target_amt:,}€{sav_txt}")
            except Exception as e_bid:
                _record("ERROR", riv_lbl, 0, str(e_bid)[:180])

        # PASS 2: Free-option prudent floor bids on contested targets using ONLY leftover slots & safe budget
        # Prioritize 1-rival auctions before 2+-rival auctions, then CORE_XI_UPGRADE, then original priority_rank.
        if deferred_floor_queue:
            deferred_floor_queue.sort(
                key=lambda item: (
                    0 if item["riv_lbl"] == "1" else 1,
                    0 if str(item["regime"]).upper() == "CORE_XI_UPGRADE" else 1,
                    int(item["priority_rank"]),
                    int(item["c_idx"]),
                )
            )
            for item in deferred_floor_queue:
                c_idx = int(item["c_idx"])
                sid = str(item["stage_id"])
                pid = int(item["player_id"])
                nombre = str(item["nombre"])
                riv_lbl = str(item["riv_lbl"])
                target_amt = int(item["floor_amt"])
                sale_info = item["sale_info"]

                def _record_p2(status_s: str, amt_i: int, detail_s: str) -> None:
                    _record_at(c_idx, sid, pid, nombre, status_s, riv_lbl, amt_i, detail_s)

                if bids_placed >= max_bids_allowed:
                    _record_p2(
                        "SKIPPED_CONTESTED",
                        0,
                        f"Descartado al detectar {riv_lbl} rival(es) sin margen (cupo {max_bids_allowed} cubierto en 1.ª pasada)",
                    )
                    continue
                if remaining_slots <= 0:
                    _record_p2("ABORTED_SQUAD_FULL", 0, f"Plantilla llena ({squad_size}/{team_max_size}) en 2.ª pasada")
                    continue
                if pid in own_comp_bid_pids:
                    _record_p2("SKIPPED_DUPLICATE_BID", 0, "Ya existe una puja saliente activa en Mercado")
                    continue

                live_ask = int(sale_info.get("ask_price") or 0)
                if live_ask > 0 and target_amt < live_ask:
                    if live_ask <= int(target_amt * 1.015):
                        target_amt = live_ask
                    else:
                        _record_p2("ABORTED_PRICE_MOVED", 0, f"Ask vivo ({live_ask:,}€) supera suelo 2.ª pasada ({target_amt:,}€)")
                        continue

                if is_ko_at_settle and live_balance < 0:
                    _record_p2("ABORTED_SOLVENCY", 0, f"Día de jornada con saldo negativo ({int(live_balance):,}€)")
                    continue
                if target_amt > remaining_api_max_bid or target_amt > remaining_safe_budget:
                    _record_p2(
                        "ABORTED_BUDGET",
                        0,
                        f"Suelo 2.ª pasada {target_amt:,}€ supera presupuesto vivo (seguro={int(remaining_safe_budget):,}€, maxBid={int(remaining_api_max_bid):,}€)",
                    )
                    continue

                try:
                    res = market_actions.place_bid(player_id=pid, amount=target_amt, seller_user_id=None)
                    res_st = str((res or {}).get("status") or "OK").strip().upper() if isinstance(res, dict) else "OK"
                    if res_st not in ("OK", "EXECUTED", "EXECUTED_LIVE", "DRY_RUN", "DRY_RUN_SIMULATED"):
                        _record_p2("ERROR", 0, f"{res_st}: {str((res or {}).get('detail', ''))[:160]}")
                        continue

                    bids_placed += 1
                    pass2_bids_placed += 1
                    remaining_api_max_bid = max(0.0, remaining_api_max_bid - float(target_amt))
                    wp_floor = 0.22 if riv_lbl == "1" else 0.08
                    reserve_w = 1.0 if is_ko_at_settle else max(0.68, wp_floor)
                    remaining_safe_budget = max(0.0, remaining_safe_budget - float(target_amt) * reserve_w)
                    remaining_slots = max(0, remaining_slots - 1)
                    own_comp_bid_pids.add(pid)

                    final_st = "DRY_RUN_SIMULATED" if self.dry_run else "EXECUTED"
                    _record_p2(final_st, target_amt, f"2.ª pasada suelo ({riv_lbl} riv) -> {target_amt:,}€ [opción gratis]")
                except Exception as e_bid:
                    _record_p2("ERROR", 0, str(e_bid)[:180])

        outcomes: List[Dict[str, Any]] = [
            outcomes_by_idx[i] for i in range(len(cartridges)) if i in outcomes_by_idx
        ]

        # Persist outcomes + audit log + idempotency marker
        if not self.dry_run:
            self.memory.update_staged_bids_batch(outcomes)
            now_dt = _now_local()
            now_ts_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            ts_key = now_dt.strftime("%Y%m%dT%H%M%S")
            sha, _, _ = _resolve_git_version_info()
            ver_str = f"{sha} | {StrategySettings.ACTIVE_ARCHETYPE} | {self.mode}"
            audit_entries: List[Dict[str, Any]] = [
                {
                    "log_id": f"{ts_key}_CICLO_PRE_MARKET_CLOSE",
                    "fecha_hora": now_ts_str,
                    "jornada": 0,
                    "fase": "PRE_MARKET_CLOSE",
                    "tipo_evento": "CICLO_AUTOPILOT",
                    "jugador": "",
                    "player_id": 0,
                    "importe_eur": int(round(live_balance)),
                    "estado": "OK",
                    "detalle": (
                        f"Cierre={target_close_date} | Evaluadas={len(cartridges)} | Pujadas={bids_placed} | "
                        f"MaxBidVivo={int(live_max_bid):,}€ | LiveRivals={'LIVE' if live_rivals_signal_active else 'BLIND'}"
                    ),
                    "version_codigo": ver_str,
                }
            ]
            for idx, o in enumerate(outcomes):
                audit_entries.append({
                    "log_id": f"{ts_key}_pc_{idx:03d}_{o['player_id']}",
                    "fecha_hora": now_ts_str,
                    "jornada": 0,
                    "fase": "PRE_MARKET_CLOSE",
                    "tipo_evento": "PUJA_MERCADO" if o["status"] == "EXECUTED" else "SNIPER_DESCARTE",
                    "jugador": o["nombre"],
                    "player_id": int(o["player_id"]),
                    "importe_eur": int(o["executed_amount"]),
                    "estado": o["status"],
                    "detalle": f"Rivales={o['live_rivals_seen'] or '-'} | {o['execution_detail']}",
                    "version_codigo": ver_str,
                })
            self.memory.record_agent_activity_batch(audit_entries)
            self.memory.mark_round_event_fired(
                event_key=event_key,
                jornada_num=0,
                trigger_type="PRE_MARKET_CLOSE",
                status="OK",
                summary=f"Modo={self.mode} | Pujadas={bids_placed}/{len(cartridges)} | LiveRivals={'LIVE' if live_rivals_signal_active else 'BLIND'}",
            )

        summary = {
            "triggered": True,
            "event_key": event_key,
            "close_date": target_close_date,
            "until_ts": live_close_ts,
            "mode": self.mode,
            "dry_run": self.dry_run,
            "live_balance": int(round(live_balance)),
            "live_max_bid_initial": int(round(live_max_bid)),
            "live_bid_count_enabled": live_bid_enabled,
            "market_has_live_bid_signal": bool(snap.get("market_has_live_bid_signal")),
            "bids_placed": bids_placed,
            "pass2_floor_bids_placed": pass2_bids_placed,
            "cartridges_evaluated": len(cartridges),
            "fetch_elapsed_sec": snap.get("elapsed_sec", 0.0),
            "outcomes": outcomes,
        }

        os.makedirs(os.path.dirname(PRE_CLOSE_LATEST_PATH) or ".", exist_ok=True)
        with open(PRE_CLOSE_LATEST_PATH, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2, default=str)

        if notify:
            summary["notifications"] = NotificationHub().dispatch_pre_close_report(summary)

        return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Fantasy Champion v3 — Ultra-Light Pre-Market-Close Bid Sniper")
    parser.add_argument("--mode", default=None, choices=["DRY_RUN", "SEMI_AUTO", "FULL_AUTO"])
    parser.add_argument("--close-date", default=None, help="Override target close_date YYYY-MM-DD")
    parser.add_argument("--lead-seconds", type=int, default=None, help="Seconds before exact `until` to fire (default 180)")
    parser.add_argument("--force", action="store_true", help="Ignore pre-close window & idempotency guards (testing)")
    parser.add_argument("--skip-sleep", action="store_true", help="Execute immediately without waiting for until-lead")
    parser.add_argument("--notify", action="store_true", help="Apply PRE_CLOSE_NOTIFY_CHANNEL policy (silent on OK by default)")
    parser.add_argument("--check-done", action="store_true", help="Print ALREADY_DONE / NO_ARMED_BIDS / NEEDS_RUN and exit")
    args = parser.parse_args()

    if args.check_done:
        mem = StrategyMemoryLedger(db_path=WAREHOUSE_DB_PATH, sync_sheets=False)
        armed = mem.get_armed_pre_close_bids(close_date=args.close_date, now_unix=int(time.time()), expire_past=False)
        if not armed:
            print("NO_ARMED_BIDS")
            return
        t_date = args.close_date or str(armed[0].get("close_date") or _now_local().strftime("%Y-%m-%d"))
        if mem.has_round_event_fired(f"{t_date}_PRE_MARKET_CLOSE"):
            print("ALREADY_DONE")
        else:
            print("NEEDS_RUN")
        return

    try:
        sniper = PreMarketCloseSniper(
            mode=args.mode,
            lead_seconds=args.lead_seconds,
        )
        res = sniper.execute(
            close_date=args.close_date,
            force=args.force,
            skip_sleep=args.skip_sleep,
            notify=args.notify,
        )
        if res.get("triggered"):
            print(
                f"🎯 Sniper PRE_MARKET_CLOSE completado ({res['close_date']}): "
                f"{res['bids_placed']}/{res['cartridges_evaluated']} pujas colocadas "
                f"[LiveRivals={'LIVE' if res.get('market_has_live_bid_signal') else 'BLIND'}, "
                f"DryRun={res['dry_run']}, Fetch={res['fetch_elapsed_sec']}s]"
            )
            for o in res.get("outcomes") or []:
                print(
                    f"  • {o['nombre']}: {o['status']} | {o['executed_amount']:,} € "
                    f"[{o['live_rivals_seen'] or '-'}] — {o['execution_detail']}"
                )
        else:
            print(f"💤 PRE_MARKET_CLOSE sin disparo: {res.get('reason')}")
            if res.get("critical_abort"):
                sys.exit(1)
    except Exception as e:
        print(f"❌ ERROR CRÍTICO EN PRE_MARKET_CLOSE: {e}")
        traceback.print_exc()
        if args.notify:
            try:
                NotificationHub().dispatch_pre_close_report(
                    {
                        "close_date": args.close_date or _now_local().strftime("%Y-%m-%d"),
                        "dry_run": (args.mode == "DRY_RUN"),
                        "error": f"{e}\n{traceback.format_exc()[:400]}",
                        "outcomes": [],
                    }
                )
            except Exception:
                pass
        sys.exit(1)


if __name__ == "__main__":
    main()
