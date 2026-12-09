"""
Walk-Forward Expected Points Engine (`ExpectedPointsEngine`)
============================================================
Calibrated specifically for AZ Finance's official scoring system:
`scoreID = 5` ("Mitjana AS i SofaScore") with active multiposition (`multiPos=True`)
and disabled coaches (`Pos 5` excluded).

Zero Lookahead Guarantee:
Every projection for date `t` and upcoming `jornada_num` ONLY consumes match
reports with `fecha_partido < t_cutoff` and daily market state `<= t`.
"""

import os
import json
import unicodedata
from functools import lru_cache
from typing import Any, Dict, List, Set, Optional, Tuple
import numpy as np
import pandas as pd
from src.utils.numeric import safe_num


POS_NORMALIZE = {
    "1": "GK",
    "2": "DF",
    "3": "MF",
    "4": "FW",
    "PORTERO": "GK",
    "DEFENSA": "DF",
    "CENTROCAMPISTA": "MF",
    "DELANTERO": "FW",
    "GK": "GK",
    "DF": "DF",
    "MF": "MF",
    "FW": "FW",
}

GOAL_BONUS_BY_LINE = {"GK": 6.0, "DF": 5.0, "MF": 4.0, "FW": 3.0}
UNAVAILABLE_STATES = {"injured", "suspended", "sanctioned", "lesionado", "sancionado", "baja"}
WARNED_STATES = {"warned", "apercibido", "yellow_card_risk"}


_TEAM_ALIASES: Dict[str, str] = {
    "athletic club": "athletic",
    "athletic bilbao": "athletic",
    "atletico de madrid": "atletico",
    "atletico madrid": "atletico",
    "fc barcelona": "barcelona",
    "rc celta": "celta",
    "celta de vigo": "celta",
    "rcd espanyol": "espanyol",
    "deportivo alaves": "alaves",
    "deportivo de la coruna": "deportivo",
    "rc deportivo": "deportivo",
    "real betis": "betis",
    "racing de santander": "racing",
    "real racing club": "racing",
    "real valladolid": "valladolid",
    "ud las palmas": "las palmas",
    "cd leganes": "leganes",
    "ca osasuna": "osasuna",
    "getafe cf": "getafe",
    "girona fc": "girona",
    "rcd mallorca": "mallorca",
    "sevilla fc": "sevilla",
    "valencia cf": "valencia",
    "villarreal cf": "villarreal",
    "elche cf": "elche",
    "levante ud": "levante",
    "malaga cf": "malaga",
}


@lru_cache(maxsize=8192)
def _norm_text(s: object) -> str:
    if s is None or (isinstance(s, float) and np.isnan(s)):
        return ""
    txt = str(s).strip().lower()
    txt = "".join(
        c for c in unicodedata.normalize("NFD", txt) if unicodedata.category(c) != "Mn"
    )
    return " ".join(txt.split())


@lru_cache(maxsize=512)
def _norm_team(s: object) -> str:
    base = _norm_text(s)
    return _TEAM_ALIASES.get(base, base)


def build_comuniate_lookup(entries: List[Tuple[str, str, Any]]) -> Dict[str, Any]:
    """
    Builds a team-aware accent/surname-tolerant lookup index from `(team, player_name, payload)` tuples.
    Handles real Biwenger vs Comuniate discrepancies:
      - Accents: `Tchouaméni` <-> `Tchouameni`
      - Short vs full names: `Berenguer` <-> `Álex Berenguer`, `Remiro` <-> `Alex Remiro`,
        `Cancelo` <-> `Joao Cancelo`, `Cepeda` <-> `Lucas Cepeda`, `Hinojo` <-> `Roger Hinojo`
      - Abbreviated first name: `Fer Niño` <-> `Fernando Niño`
    """
    by_team_exact: Dict[Tuple[str, str], Any] = {}
    by_name_exact: Dict[str, Any] = {}
    by_name_count: Dict[str, int] = {}
    by_team_list: Dict[str, List[Tuple[str, Tuple[str, ...], Any]]] = {}
    teams_present: Set[str] = set()

    for raw_eq, raw_nm, payload in entries:
        nm = _norm_text(raw_nm)
        if not nm:
            continue
        eq = _norm_team(raw_eq)
        if eq:
            teams_present.add(eq)
            by_team_exact[(eq, nm)] = payload
            toks = tuple(t for t in nm.split() if len(t) >= 2)
            by_team_list.setdefault(eq, []).append((nm, toks, payload))
        by_name_count[nm] = by_name_count.get(nm, 0) + 1
        by_name_exact[nm] = payload

    unique_by_name = {nm: val for nm, val in by_name_exact.items() if by_name_count.get(nm, 0) == 1}
    return {
        "by_team_exact": by_team_exact,
        "unique_by_name": unique_by_name,
        "by_name_exact": by_name_exact,
        "by_team_list": by_team_list,
        "teams_present": teams_present,
    }


def lookup_comuniate_entry(lookup: Dict[str, Any], raw_team: object, raw_name: object) -> Optional[Any]:
    """Resolves a player's Comuniate payload cleanly with exact, token-subset, and unique-surname matching."""
    nm = _norm_text(raw_name)
    if not nm:
        return None
    eq = _norm_team(raw_team)

    # 1. Exact (team, name)
    if eq:
        hit = lookup["by_team_exact"].get((eq, nm))
        if hit is not None:
            return hit

    # 2. Globally unique exact name
    hit = lookup["unique_by_name"].get(nm)
    if hit is not None:
        return hit

    # 3. Within-team token-subset & surname matching (handles `Berenguer` <-> `Alex Berenguer`, `Fer Nino` <-> `Fernando Nino`)
    team_entries = lookup["by_team_list"].get(eq, []) if eq else []
    if team_entries:
        q_toks = tuple(t for t in nm.split() if len(t) >= 2)
        q_set = set(q_toks)
        if q_set:
            subset_hits = [
                pay for _, c_toks, pay in team_entries
                if q_set.issubset(set(c_toks)) or set(c_toks).issubset(q_set)
            ]
            if len(subset_hits) == 1:
                return subset_hits[0]
        if q_toks and len(q_toks[-1]) >= 4:
            q_last = q_toks[-1]
            last_hits = [
                pay for _, c_toks, pay in team_entries
                if c_toks and (c_toks[-1] == q_last or q_last in c_toks)
            ]
            if len(last_hits) == 1:
                return last_hits[0]
            # First-name prefix + matching surname (e.g. `fer nino` -> `fernando nino`)
            if len(q_toks) >= 2 and len(last_hits) > 1:
                pref = q_toks[0][:3]
                pref_hits = [
                    pay for _, c_toks, pay in team_entries
                    if len(c_toks) >= 2 and c_toks[-1] == q_last and c_toks[0].startswith(pref)
                ]
                if len(pref_hits) == 1:
                    return pref_hits[0]

    # 4. Fallback non-unique exact name (only if team wasn't known)
    if not eq:
        return lookup["by_name_exact"].get(nm)
    return None


@lru_cache(maxsize=256)
def normalize_position(pos_val: object) -> str:
    if pos_val is None:
        return ""
    raw = str(pos_val).strip().upper()
    if "," in raw:
        raw = raw.split(",")[0].strip()
    return POS_NORMALIZE.get(raw, "")


def _parse_win_prob(raw_val: object, default_prob: float) -> float:
    """Parses win probability in either [0, 1] decimal scale or [0, 100] percentage scale."""
    val = safe_num(raw_val, -1.0)
    if val <= 0.0:
        return float(default_prob)
    prob = val / 100.0 if val > 1.0 else val
    return float(np.clip(prob, 0.03, 0.95))


def _calibrate_effective_p_start(p_start: float, from_comuniate: bool) -> float:
    """
    Calibrates raw Comuniate pre-match starter probability into empirical start rate
    (verified on J13–J15 true pre-match snapshots: 100% Comuniate starts ~93–94% actually;
    50–60% Comuniate starts ~68–72%). Keeps external `p_start` column untouched for UI/rules.
    """
    p = float(np.clip(p_start, 0.0, 1.0))
    if not from_comuniate:
        return p
    if p >= 0.95:
        return 0.94
    if 0.45 <= p <= 0.65:
        return float(np.clip(p + 0.09, 0.0, 0.85))
    if 0.25 <= p < 0.45:
        return float(np.clip(p + 0.06, 0.0, 0.60))
    return p


class ExpectedPointsEngine:
    """
    Computes player Expected Points (`xP`) across all valid multiposition lines
    (`xP_GK`, `xP_DF`, `xP_MF`, `xP_FW`, and `xP_best`) for an upcoming round.
    """

    def __init__(
        self,
        multipos_csv_path: str = "./data/players_transformed.csv",
        bonus_clean_sheet: Optional[bool] = None,
        live_delta_path: str = "./data/raw/live_delta_state.json",
        live_user_path: str = "./data/raw/live_user_state.json",
    ):
        self.multipos_map: Dict[int, Set[str]] = {}
        self.primary_pos_map: Dict[int, str] = {}
        # Optional causal linear calibration (slope, intercept) fitted strictly on past rounds
        self._cal_slope: float = 1.0
        self._cal_intercept: float = 0.0
        self._cal_fitted_n: int = 0
        if bonus_clean_sheet is not None:
            self.bonus_clean_sheet = bool(bonus_clean_sheet)
        else:
            try:
                from src.tools.strategy_engine.league_rules import LeagueRulesEngine
                self.bonus_clean_sheet = bool(LeagueRulesEngine.load().bonus_clean_sheet_eur > 0)
            except Exception:
                self.bonus_clean_sheet = False

        self._load_multiposition_catalog(multipos_csv_path)
        self._load_multiposition_from_json(live_delta_path)
        self._load_multiposition_from_json(live_user_path)

    def _load_multiposition_catalog(self, path: str) -> None:
        if not path or not os.path.exists(path):
            return
        try:
            df = pd.read_csv(path)
            for _, r in df.iterrows():
                try:
                    pid = int(r["PLAYER_ID"])
                except (KeyError, ValueError, TypeError):
                    continue
                prim = normalize_position(r.get("PLAYER_POSITION", ""))
                valid_set: Set[str] = set()
                if prim:
                    valid_set.add(prim)
                    self.primary_pos_map[pid] = prim
                alt = r.get("PLAYER_ALT_POSITIONS")
                if pd.notna(alt) and str(alt).strip():
                    for token in str(alt).split(","):
                        np_tok = normalize_position(token)
                        if np_tok:
                            valid_set.add(np_tok)
                if valid_set:
                    self.multipos_map[pid] = valid_set
        except Exception:
            pass

    def _load_multiposition_from_json(self, path: str) -> int:
        """Hydrates multiposition sets from cached `live_delta_state.json` or `live_user_state.json`."""
        if not path or not os.path.exists(path):
            return 0
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            return self.update_multipos_map(payload)
        except Exception:
            return 0

    def update_multipos_map(self, source: Optional[Dict[str, Any]]) -> int:
        """
        Merges live multiposition definitions into `self.multipos_map` (overriding stale CSV entries).
        Accepts:
          - Full `FastDeltaRefresh` dict (`multipos_map` and/or `live_player_status[*].alt_positions`)
          - Raw `/api/v2/user` JSON (`players` and/or `lineup.players` with `position` & `altPositions`)
          - Direct `{player_id: [lines]}` mapping
        """
        if not isinstance(source, dict) or not source:
            return 0
        updated = 0

        # 1. Explicit `multipos_map` from FastDeltaRefresh
        mp_dict = source.get("multipos_map")
        if isinstance(mp_dict, dict):
            for raw_pid, raw_lines in mp_dict.items():
                try:
                    pid = int(raw_pid)
                except (ValueError, TypeError):
                    continue
                if pid <= 0 or not isinstance(raw_lines, (list, tuple, set)):
                    continue
                norm_set = {normalize_position(tok) for tok in raw_lines}
                norm_set = {ln for ln in norm_set if ln in ("GK", "DF", "MF", "FW")}
                if norm_set:
                    self.multipos_map[pid] = norm_set
                    updated += 1

        # 2. `live_player_status` from FastDeltaRefresh CDN payload
        lps = source.get("live_player_status")
        if isinstance(lps, dict):
            for raw_pid, p_info in lps.items():
                if not isinstance(p_info, dict):
                    continue
                try:
                    pid = int(raw_pid)
                except (ValueError, TypeError):
                    continue
                if pid <= 0:
                    continue
                prim = normalize_position(p_info.get("position", ""))
                alts = p_info.get("alt_positions") or p_info.get("altPositions") or []
                norm_set: Set[str] = set()
                if prim:
                    norm_set.add(prim)
                    self.primary_pos_map[pid] = prim
                if isinstance(alts, str):
                    alts = [tok.strip() for tok in alts.split(",") if tok.strip()]
                if isinstance(alts, (list, tuple, set)):
                    for tok in alts:
                        nl = normalize_position(tok)
                        if nl:
                            norm_set.add(nl)
                if norm_set and (pid not in self.multipos_map or len(norm_set) >= len(self.multipos_map[pid])):
                    self.multipos_map[pid] = norm_set
                    updated += 1

        # 3. Raw `/api/v2/user` snapshot (`players` & `lineup.players`)
        raw_player_lists: List[Any] = []
        if isinstance(source.get("players"), list):
            raw_player_lists.extend(source["players"])
        lu_obj = source.get("lineup")
        if isinstance(lu_obj, dict) and isinstance(lu_obj.get("players"), list):
            raw_player_lists.extend(lu_obj["players"])
        for p_obj in raw_player_lists:
            if not isinstance(p_obj, dict) or not p_obj.get("id"):
                continue
            try:
                pid = int(p_obj["id"])
            except (ValueError, TypeError):
                continue
            if pid <= 0:
                continue
            prim = normalize_position(p_obj.get("position", ""))
            alts = p_obj.get("altPositions") or []
            norm_set = set()
            if prim:
                norm_set.add(prim)
                self.primary_pos_map[pid] = prim
            if isinstance(alts, (list, tuple, set)):
                for tok in alts:
                    nl = normalize_position(tok)
                    if nl:
                        norm_set.add(nl)
            if norm_set and (pid not in self.multipos_map or len(norm_set) > len(self.multipos_map[pid])):
                self.multipos_map[pid] = norm_set
                updated += 1

        # 4. Direct `{pid: [lines]}` mapping fallback
        if not any(k in source for k in ("multipos_map", "live_player_status", "players", "lineup")):
            for raw_pid, raw_lines in source.items():
                try:
                    pid = int(raw_pid)
                except (ValueError, TypeError):
                    continue
                if pid <= 0 or not isinstance(raw_lines, (list, tuple, set)):
                    continue
                norm_set = {normalize_position(tok) for tok in raw_lines}
                norm_set = {ln for ln in norm_set if ln in ("GK", "DF", "MF", "FW")}
                if norm_set:
                    self.multipos_map[pid] = norm_set
                    updated += 1

        return updated

    def get_valid_lines(self, player_id: int, fallback_pos: object = None) -> Set[str]:
        prim = normalize_position(fallback_pos) or self.primary_pos_map.get(int(player_id), "")
        lines = set(self.multipos_map.get(int(player_id), set()))
        if prim:
            lines.add(prim)
        return {l for l in lines if l in ("GK", "DF", "MF", "FW")}

    def compute_xp_table(
        self,
        df_market_today: pd.DataFrame,
        df_reports_past: pd.DataFrame,
        df_calendar: pd.DataFrame,
        target_jornada_num: int,
        df_comuniate_round: Optional[pd.DataFrame] = None,
    ) -> pd.DataFrame:
        """
        Produces an enriched DataFrame indexed by `player_id` with:
        - `natural_pos`, `valid_lines`
        - `is_available`, `p_start`, `match_multiplier`, `expected_goals`
        - `xp_base`, `xp_GK`, `xp_DF`, `xp_MF`, `xp_FW`, `xp_best`, `best_line`
        """
        if df_market_today is None or df_market_today.empty:
            return pd.DataFrame()

        mkt = df_market_today.copy()
        mkt["player_id"] = pd.to_numeric(mkt["player_id"], errors="coerce").fillna(0).astype(int)
        mkt = mkt[mkt["player_id"] > 0].drop_duplicates(subset=["player_id"], keep="last")

        # Filter out coaches ("Pos 5")
        raw_pos_vals = mkt["posicion"].tolist()
        nat_pos_list = [normalize_position(v) for v in raw_pos_vals]
        keep_mask = [p in ("GK", "DF", "MF", "FW") for p in nat_pos_list]
        if not any(keep_mask):
            return pd.DataFrame()
        mkt = mkt.loc[keep_mask].copy()
        mkt["natural_pos"] = [p for p, k in zip(nat_pos_list, keep_mask) if k]

        # 1. Build Historical Rolling Performance Stats + Causal Team/Opponent Strength (Strictly Past Matches!)
        hist_stats: Dict[int, Tuple[float, float, float, float, float, float, float]] = {}
        # Maps pid -> (n_starts, n_apps, obs_pts_starter, obs_pts_sub, goals_per_90, recent_start_rate, recent_sub_rate)
        team_strength_ratio: Dict[str, float] = {}
        opp_conceded_ratio: Dict[Tuple[str, str], float] = {}
        if df_reports_past is not None and not df_reports_past.empty:
            has_preparsed = (
                "es_titular_num" in df_reports_past.columns
                and np.issubdtype(df_reports_past["player_id"].dtype, np.integer)
                and np.issubdtype(df_reports_past["puntos_biwenger"].dtype, np.floating)
            )
            if has_preparsed:
                rep = df_reports_past
            else:
                rep = df_reports_past.copy()
                rep["player_id"] = pd.to_numeric(rep["player_id"], errors="coerce").fillna(0).astype(int)
                rep["puntos_biwenger"] = pd.to_numeric(rep["puntos_biwenger"], errors="coerce").fillna(0.0)
                if "puntos_sofascore" in rep.columns:
                    rep["puntos_sofascore"] = pd.to_numeric(rep["puntos_sofascore"], errors="coerce")
                else:
                    rep["puntos_sofascore"] = np.nan
                rep["minutos_jugados"] = pd.to_numeric(
                    rep["minutos_jugados"] if "minutos_jugados" in rep.columns else pd.Series(0.0, index=rep.index),
                    errors="coerce",
                ).fillna(0.0)
                rep["goles"] = pd.to_numeric(
                    rep["goles"] if "goles" in rep.columns else pd.Series(0.0, index=rep.index),
                    errors="coerce",
                ).fillna(0.0)
                rep["es_titular_num"] = (
                    rep.get("es_titular", pd.Series(0, index=rep.index))
                    .astype(str)
                    .str.strip()
                    .str.upper()
                    .isin(["1", "TRUE", "SÍ", "SI"])
                    .astype(float)
                )

            if "fecha_partido" in rep.columns and not rep["fecha_partido"].is_monotonic_increasing:
                rep = rep.sort_values("fecha_partido", kind="mergesort")

            # Accumulate per-player arrays + team/rival strength in a single linear O(N) pass
            acc_recent: Dict[int, List[Tuple[float, float]]] = {}
            acc_start_s5: Dict[int, List[float]] = {}
            acc_start_s2: Dict[int, List[float]] = {}
            acc_sub_pts: Dict[int, List[float]] = {}
            acc_all_apps: Dict[int, int] = {}
            acc_mins: Dict[int, float] = {}
            acc_goals: Dict[int, float] = {}

            # Team-level recent matches (for true DNP-aware recent_start_rate over last 5 team games)
            has_team_match_keys = ("equipo" in rep.columns and "match_id" in rep.columns)
            team_match_order: Dict[str, List[int]] = {}
            team_match_seen: Dict[str, Set[int]] = {}
            player_last_team: Dict[int, str] = {}
            player_match_perf: Dict[int, Dict[int, Tuple[float, float]]] = {}

            # Causal team strength & opponent points conceded by position (strictly past starters)
            has_match_meta = ("equipo" in rep.columns and "rival" in rep.columns)
            team_pts_sum: Dict[str, float] = {}
            team_pts_cnt: Dict[str, int] = {}
            opp_pos_sum: Dict[Tuple[str, str], float] = {}
            opp_pos_cnt: Dict[Tuple[str, str], int] = {}
            lg_pos_sum: Dict[str, float] = {"GK": 0.0, "DF": 0.0, "MF": 0.0, "FW": 0.0}
            lg_pos_cnt: Dict[str, int] = {"GK": 0, "DF": 0, "MF": 0, "FW": 0}
            lg_all_sum = 0.0
            lg_all_cnt = 0

            rep_pids = rep["player_id"].values
            rep_pts = rep["puntos_biwenger"].values
            rep_sofa = rep["puntos_sofascore"].values if "puntos_sofascore" in rep.columns else np.full(len(rep), np.nan)
            rep_nota_sf = (
                pd.to_numeric(rep["nota_sofascore"], errors="coerce").values
                if "nota_sofascore" in rep.columns
                else np.full(len(rep), np.nan)
            )
            rep_mins = rep["minutos_jugados"].values
            rep_goles = rep["goles"].values if "goles" in rep.columns else np.zeros(len(rep))
            rep_tits = rep["es_titular_num"].values
            rep_eqs = rep["equipo"].values if "equipo" in rep.columns else None
            rep_rivs = rep["rival"].values if "rival" in rep.columns else None
            rep_poss = rep["posicion"].values if "posicion" in rep.columns else None
            rep_mids = pd.to_numeric(rep["match_id"], errors="coerce").fillna(0).astype(int).values if "match_id" in rep.columns else None

            for idx_r in range(len(rep_pids)):
                pid_i = int(rep_pids[idx_r])
                if pid_i <= 0:
                    continue
                mn_f = float(rep_mins[idx_r])
                tt_f = float(rep_tits[idx_r])
                pt_f = float(rep_pts[idx_r])

                eq_norm = _norm_team(rep_eqs[idx_r]) if rep_eqs is not None else ""
                mid_i = int(rep_mids[idx_r]) if rep_mids is not None else 0
                if has_team_match_keys and eq_norm and mid_i > 0:
                    player_last_team[pid_i] = eq_norm
                    seen_set = team_match_seen.get(eq_norm)
                    if seen_set is None:
                        team_match_seen[eq_norm] = {mid_i}
                        team_match_order[eq_norm] = [mid_i]
                    elif mid_i not in seen_set:
                        seen_set.add(mid_i)
                        team_match_order[eq_norm].append(mid_i)
                    pm = player_match_perf.get(pid_i)
                    if pm is None:
                        player_match_perf[pid_i] = {mid_i: (mn_f, tt_f)}
                    else:
                        pm[mid_i] = (mn_f, tt_f)

                lst_r = acc_recent.get(pid_i)
                if lst_r is None:
                    acc_recent[pid_i] = [(mn_f, tt_f)]
                else:
                    lst_r.append((mn_f, tt_f))

                if mn_f > 0.0:
                    sf_raw = rep_sofa[idx_r]
                    nsf_raw = rep_nota_sf[idx_r]
                    sf_is_valid = (
                        sf_raw is not None
                        and not (isinstance(sf_raw, (float, np.floating)) and np.isnan(sf_raw))
                        and (float(sf_raw) != 0.0 or (nsf_raw is not None and not (isinstance(nsf_raw, (float, np.floating)) and np.isnan(nsf_raw)) and float(nsf_raw) > 0.0))
                    )
                    acc_all_apps[pid_i] = acc_all_apps.get(pid_i, 0) + 1

                    if tt_f > 0.5 or mn_f >= 45.0:
                        lst_s5 = acc_start_s5.get(pid_i)
                        if lst_s5 is None:
                            acc_start_s5[pid_i] = [pt_f]
                        else:
                            lst_s5.append(pt_f)
                        if sf_is_valid:
                            lst_s2 = acc_start_s2.get(pid_i)
                            if lst_s2 is None:
                                acc_start_s2[pid_i] = [float(sf_raw)]
                            else:
                                lst_s2.append(float(sf_raw))

                        if has_match_meta and eq_norm:
                            team_pts_sum[eq_norm] = team_pts_sum.get(eq_norm, 0.0) + pt_f
                            team_pts_cnt[eq_norm] = team_pts_cnt.get(eq_norm, 0) + 1
                            lg_all_sum += pt_f
                            lg_all_cnt += 1
                            riv_norm = _norm_team(rep_rivs[idx_r]) if rep_rivs is not None else ""
                            pos_norm = normalize_position(rep_poss[idx_r]) if rep_poss is not None else ""
                            if riv_norm and pos_norm in lg_pos_sum:
                                k_op = (riv_norm, pos_norm)
                                opp_pos_sum[k_op] = opp_pos_sum.get(k_op, 0.0) + pt_f
                                opp_pos_cnt[k_op] = opp_pos_cnt.get(k_op, 0) + 1
                                lg_pos_sum[pos_norm] += pt_f
                                lg_pos_cnt[pos_norm] += 1
                    else:
                        lst_sub = acc_sub_pts.get(pid_i)
                        if lst_sub is None:
                            acc_sub_pts[pid_i] = [pt_f]
                        else:
                            lst_sub.append(pt_f)

                    acc_mins[pid_i] = acc_mins.get(pid_i, 0.0) + mn_f
                    acc_goals[pid_i] = acc_goals.get(pid_i, 0.0) + float(rep_goles[idx_r])

            if lg_all_cnt >= 20:
                lg_avg = max(2.5, lg_all_sum / lg_all_cnt)
                for eq_k, s_val in team_pts_sum.items():
                    c_val = team_pts_cnt[eq_k]
                    shrunk = (s_val + 25.0 * lg_avg) / (c_val + 25.0)
                    team_strength_ratio[eq_k] = float(np.clip(shrunk / lg_avg, 0.85, 1.18))
                for (riv_k, pos_k), s_val in opp_pos_sum.items():
                    c_val = opp_pos_cnt[(riv_k, pos_k)]
                    lg_p = (lg_pos_sum[pos_k] / lg_pos_cnt[pos_k]) if lg_pos_cnt[pos_k] >= 10 else lg_avg
                    shrunk = (s_val + 18.0 * lg_p) / (c_val + 18.0)
                    opp_conceded_ratio[(riv_k, pos_k)] = float(np.clip(shrunk / max(2.5, lg_p), 0.86, 1.16))

            def _ema_gentle(vals: List[float]) -> float:
                n = len(vals)
                if n == 1:
                    return vals[0]
                w = np.exp(np.linspace(-0.70, 0.0, n))
                return float(np.dot(vals, w) / w.sum())

            for pid_i, rec_list in acc_recent.items():
                # Player's last 3 appearances (protects stars returning from injury who started before injury!)
                recent3 = rec_list[-3:]
                n_rec3 = len(recent3)
                app_recent_start = sum(t for _, t in recent3) / n_rec3
                app_recent_sub = sum(1.0 for m, t in recent3 if m > 0.0 and t == 0.0) / n_rec3

                # Blend lightly with DNP-aware last-5 team matches so chronic bench players decay
                # without crushing fit stars returning from a 2-match injury!
                eq_p = player_last_team.get(pid_i, "")
                tm_mids = team_match_order.get(eq_p) if eq_p else None
                if tm_mids and len(tm_mids) >= 3:
                    last5_mids = tm_mids[-5:]
                    pm_map = player_match_perf.get(pid_i, {})
                    n_rec5 = len(last5_mids)
                    team_recent_start = sum(1.0 for m_k in last5_mids if pm_map.get(m_k, (0.0, 0.0))[1] > 0.5) / n_rec5
                    team_recent_sub = sum(
                        1.0 for m_k in last5_mids
                        if pm_map.get(m_k, (0.0, 0.0))[0] > 0.0 and pm_map.get(m_k, (0.0, 0.0))[1] <= 0.5
                    ) / n_rec5
                    recent_start = 0.72 * app_recent_start + 0.28 * team_recent_start
                    recent_sub = 0.70 * app_recent_sub + 0.30 * team_recent_sub
                else:
                    recent_start = app_recent_start
                    recent_sub = app_recent_sub

                n_apps = float(acc_all_apps.get(pid_i, 0))
                if n_apps <= 0.0:
                    hist_stats[pid_i] = (0.0, 0.0, 0.0, 1.6, 0.0, 0.0, 0.15)
                    continue

                start_s5 = acc_start_s5.get(pid_i)
                if start_s5:
                    n_starts = float(len(start_s5))
                    # Winsorize isolated early-season 1-3 match spikes so luck doesn't trigger Optimizer's Curse
                    calc_s5 = [float(np.clip(v, -2.0, 12.0)) for v in start_s5] if len(start_s5) <= 3 else start_s5
                    mean_s5 = sum(calc_s5) / len(calc_s5)
                    ema_s5 = _ema_gentle(calc_s5)
                    start_s2 = acc_start_s2.get(pid_i)
                    if start_s2 and len(start_s2) >= max(1, int(0.5 * len(start_s5))):
                        calc_s2 = [float(np.clip(v, -2.0, 12.0)) for v in start_s2] if len(start_s2) <= 3 else start_s2
                        # Align SofaScore (score2) mean to score5 (+0.40 empirical AS-SofaScore offset)
                        # so we gain SofaScore's lower variance WITHOUT systematic downward bias!
                        mean_s2_aligned = (sum(calc_s2) / len(calc_s2)) + 0.40
                        obs_starter = 0.55 * mean_s5 + 0.30 * mean_s2_aligned + 0.15 * ema_s5
                    else:
                        obs_starter = 0.70 * mean_s5 + 0.30 * ema_s5
                else:
                    n_starts = 0.0
                    obs_starter = 0.0

                sub_list = acc_sub_pts.get(pid_i)
                if sub_list:
                    obs_sub = float(np.clip(sum(sub_list) / len(sub_list), 0.8, 4.8))
                else:
                    obs_sub = float(np.clip(obs_starter * 0.42 if obs_starter > 0 else 1.6, 1.1, 4.0))

                tot_mins = acc_mins.get(pid_i, 0.0)
                tot_goals = acc_goals.get(pid_i, 0.0)
                goals_per_90 = float(np.clip((tot_goals / max(tot_mins, 90.0)) * 90.0, 0.0, 1.1))
                hist_stats[pid_i] = (n_starts, n_apps, obs_starter, obs_sub, goals_per_90, recent_start, max(0.18, recent_sub))

        # 2. Build Matchup Context for `target_jornada_num` from `Partidos_Calendario`
        # Maps normalized team_name -> (is_home, win_prob, xg_for, xg_against, rival_norm, has_explicit_odds)
        team_match_ctx: Dict[str, Tuple[bool, float, float, float, str, bool]] = {}
        postponed_teams: Set[str] = set()
        if df_calendar is not None and not df_calendar.empty and target_jornada_num > 0:
            jn_vals = pd.to_numeric(df_calendar["jornada_num"], errors="coerce").fillna(-1).astype(int).values
            cal_j = df_calendar[jn_vals == int(target_jornada_num)].copy()
            if not cal_j.empty:
                # Split-round date-cluster filter ONLY for genuine multi-month split rounds (e.g. Supercopa J23:
                # 2 games in Dec vs 8 games >= 25 days later in Feb), NEVER for normal 1-game early kickoffs like J6!
                if "fecha_hora" in cal_j.columns:
                    f_dts = pd.to_datetime(cal_j["fecha_hora"], errors="coerce")
                    if f_dts.notna().sum() >= 4:
                        min_dt = f_dts.min()
                        med_dt = f_dts.median()
                        if (med_dt - min_dt).days >= 25:
                            cal_j = cal_j[f_dts <= (min_dt + pd.Timedelta(days=7))].copy()
                if "part" in cal_j.columns:
                    cal_j = cal_j.sort_values("part", kind="mergesort")
                locs = cal_j["local"].values if "local" in cal_j.columns else [""] * len(cal_j)
                viss = cal_j["visitante"].values if "visitante" in cal_j.columns else [""] * len(cal_j)
                p1s = cal_j["prob_local_1"].values if "prob_local_1" in cal_j.columns else [None] * len(cal_j)
                p2s = cal_j["prob_visitante_2"].values if "prob_visitante_2" in cal_j.columns else [None] * len(cal_j)
                xgls = cal_j["xg_local_eci"].values if "xg_local_eci" in cal_j.columns else [0.0] * len(cal_j)
                xgvs = cal_j["xg_visitante_eci"].values if "xg_visitante_eci" in cal_j.columns else [0.0] * len(cal_j)
                ests = cal_j["estado_partido"].values if "estado_partido" in cal_j.columns else ["pending"] * len(cal_j)
                for l_r, v_r, p1_r, p2_r, xgl_r, xgv_r, st_r in zip(locs, viss, p1s, p2s, xgls, xgvs, ests):
                    loc = _norm_team(l_r)
                    vis = _norm_team(v_r)
                    st_low = str(st_r or "pending").strip().lower()
                    if st_low in ("postponed", "aplazado", "suspended", "cancelled"):
                        if loc:
                            postponed_teams.add(loc)
                            team_match_ctx.pop(loc, None)
                        if vis:
                            postponed_teams.add(vis)
                            team_match_ctx.pop(vis, None)
                        continue
                    has_explicit_odds = (safe_num(p1_r, -1.0) > 0.0 and safe_num(p2_r, -1.0) > 0.0)
                    if has_explicit_odds:
                        p1 = _parse_win_prob(p1_r, 0.42)
                        p2 = _parse_win_prob(p2_r, 0.30)
                    else:
                        # Causal team-strength fallback when bookmaker odds are missing (e.g., J11, J12, J15, J16)
                        s_loc = team_strength_ratio.get(loc, 1.0) * 1.06
                        s_vis = team_strength_ratio.get(vis, 1.0)
                        edge = float(np.clip(s_loc / max(0.2, s_loc + s_vis), 0.25, 0.78))
                        p1 = float(np.clip(0.75 * edge, 0.14, 0.74))
                        p2 = float(np.clip(0.75 * (1.0 - edge), 0.10, 0.68))
                    xgl_raw = safe_num(xgl_r, 0.0)
                    xgv_raw = safe_num(xgv_r, 0.0)
                    xgl = float(xgl_raw) if xgl_raw > 0.0 else float(np.clip(0.75 + 1.80 * p1, 0.70, 2.50))
                    xgv = float(xgv_raw) if xgv_raw > 0.0 else float(np.clip(0.65 + 1.80 * p2, 0.60, 2.40))
                    if loc:
                        postponed_teams.discard(loc)
                        team_match_ctx[loc] = (True, p1, xgl, xgv, vis, has_explicit_odds)
                    if vis:
                        postponed_teams.discard(vis)
                        team_match_ctx[vis] = (False, p2, xgv, xgl, loc, has_explicit_odds)
        has_round_schedule = (len(team_match_ctx) > 0 or len(postponed_teams) > 0)

        # 3. Build Comuniate Starter Map for `target_jornada_num` (accent, team-alias & surname-aware)
        comuniate_entries: List[Tuple[str, str, Tuple[float, bool]]] = []
        has_comuniate_round = (df_comuniate_round is not None and not df_comuniate_round.empty)
        if has_comuniate_round:
            c_n = df_comuniate_round["nombre"].values if "nombre" in df_comuniate_round.columns else [""] * len(df_comuniate_round)
            c_e = df_comuniate_round["equipo"].values if "equipo" in df_comuniate_round.columns else [""] * len(df_comuniate_round)
            c_t = df_comuniate_round["titularidad"].values if "titularidad" in df_comuniate_round.columns else [""] * len(df_comuniate_round)
            c_s = df_comuniate_round["suplente"].values if "suplente" in df_comuniate_round.columns else [""] * len(df_comuniate_round)
            c_d = df_comuniate_round["duda"].values if "duda" in df_comuniate_round.columns else ["0"] * len(df_comuniate_round)
            for nm_r, eq_r, tit_r, sup_r, dud_r in zip(c_n, c_e, c_t, c_s, c_d):
                raw_tit = str(tit_r).replace("%", "").replace(",", ".").strip()
                try:
                    p_st = float(raw_tit)
                    if p_st > 1.0:
                        p_st /= 100.0
                except ValueError:
                    p_st = 0.75 if not str(sup_r).strip() else 0.55
                is_duda = str(dud_r).strip() in ("1", "True", "true", "SÍ")
                val_tup = (float(min(1.0, max(0.0, p_st))), is_duda)
                comuniate_entries.append((str(eq_r or ""), str(nm_r or ""), val_tup))
        comuniate_lookup = build_comuniate_lookup(comuniate_entries)
        comuniate_teams_present: Set[str] = comuniate_lookup["teams_present"]

        # 4. Score Every Player & Multiposition Line via flat array iteration (zero iterrows)
        n_m = len(mkt)
        pids_arr = mkt["player_id"].values
        nat_pos_arr = mkt["natural_pos"].values
        nombre_arr = mkt["nombre"].values if "nombre" in mkt.columns else [""] * n_m
        equipo_arr = mkt["equipo"].values if "equipo" in mkt.columns else [""] * n_m
        estado_arr = mkt["estado"].values if "estado" in mkt.columns else ["ok"] * n_m
        precio_arr = pd.to_numeric(mkt["precio"], errors="coerce").fillna(150_000.0).values
        pts_last_arr = pd.to_numeric(mkt["puntos_last_season"], errors="coerce").fillna(0.0).values if "puntos_last_season" in mkt.columns else np.zeros(n_m)
        raw_ct_arr = mkt["comuniate_titular"].values if "comuniate_titular" in mkt.columns else [None] * n_m

        out_pid: List[int] = []
        out_nombre: List[str] = []
        out_equipo: List[str] = []
        out_nat_pos: List[str] = []
        out_valid_lines: List[str] = []
        out_is_avail: List[bool] = []
        out_estado: List[str] = []
        out_p_start: List[float] = []
        out_p_start_h: List[float] = []
        out_xp_h: List[float] = []
        out_mm: List[float] = []
        out_xp_base: List[float] = []
        out_xp_gk: List[float] = []
        out_xp_df: List[float] = []
        out_xp_mf: List[float] = []
        out_xp_fw: List[float] = []
        out_xp_best: List[float] = []
        out_best_line: List[str] = []

        log1p_14 = float(np.log1p(14.0))
        default_g90_map = {"GK": 0.0, "DF": 0.04, "MF": 0.11, "FW": 0.28}

        for i in range(n_m):
            pid = int(pids_arr[i])
            nat_pos = str(nat_pos_arr[i])
            valid_lines = self.get_valid_lines(pid, nat_pos)
            nombre = str(nombre_arr[i] or "")
            equipo = str(equipo_arr[i] or "")
            norm_nm = _norm_text(nombre)
            norm_eq = _norm_team(equipo)

            est_raw = estado_arr[i]
            estado = str(est_raw if est_raw is not None and est_raw == est_raw else "ok").strip().lower() or "ok"
            is_avail = estado not in UNAVAILABLE_STATES
            is_warned = (estado in WARNED_STATES) or ("apercib" in estado)

            precio = float(precio_arr[i]) if precio_arr[i] > 0 else 150_000.0
            pts_last_yr = float(pts_last_arr[i])

            # Empirically calibrated position-specific price prior (calibrated on clean scoreID=5 starters)
            log_price_term = float(np.log1p(max(0.0, precio - 150_000.0) / 1_200_000.0)) / log1p_14
            if nat_pos == "GK":
                price_prior = 3.6 + 2.4 * log_price_term
            elif nat_pos == "DF":
                price_prior = 2.6 + 3.8 * log_price_term
            elif nat_pos == "MF":
                price_prior = 2.5 + 4.3 * log_price_term
            else:
                price_prior = 2.4 + 4.5 * log_price_term
            if pts_last_yr > 30.0:
                last_yr_per_game = min(8.5, max(2.2, pts_last_yr / 33.0))
                prior_starter_pts = 0.55 * price_prior + 0.45 * last_yr_per_game
            else:
                prior_starter_pts = price_prior

            hs = hist_stats.get(pid)
            if hs is not None:
                n_starts, n_apps, ema_st, ema_sub, g90_hist, rec_st_rate, rec_sub_rate = hs
            else:
                n_starts, n_apps, ema_st, ema_sub, g90_hist, rec_st_rate, rec_sub_rate = 0.0, 0.0, 0.0, 1.6, 0.0, 0.0, 0.25

            if n_starts > 0.0:
                # Stronger Empirical Bayes shrinkage (k=7.5) eliminates Optimizer's Curse on hot streaks
                w_obs = n_starts / (n_starts + 7.5)
                exp_pts_if_start = w_obs * ema_st + (1.0 - w_obs) * prior_starter_pts
                exp_pts_if_sub = ema_sub
            elif n_apps > 0.0:
                # Only short sub cameos so far: anchor starter expectation cleanly to market/historical prior
                exp_pts_if_start = prior_starter_pts
                exp_pts_if_sub = ema_sub
            else:
                exp_pts_if_start = prior_starter_pts * (1.0 if precio >= 4_500_000.0 else 0.95)
                exp_pts_if_sub = max(1.1, prior_starter_pts * 0.35)

            # Determine starter probability (`p_start`) without lookahead
            is_duda = estado in ("doubt", "duda", "doubtful")
            p_start: Optional[float] = None
            from_comuniate = False

            c_hit = lookup_comuniate_entry(comuniate_lookup, equipo, nombre) if has_comuniate_round else None
            if c_hit is not None:
                p_start, c_duda = c_hit
                is_duda = is_duda or c_duda
                from_comuniate = True
            else:
                raw_ct = raw_ct_arr[i]
                if raw_ct is not None and raw_ct == raw_ct:
                    sct = str(raw_ct).replace("%", "").replace(",", ".").strip()
                    if sct and sct not in ("nan", "None"):
                        try:
                            val_ct = float(sct)
                            p_start = val_ct / 100.0 if val_ct > 1.0 else val_ct
                            from_comuniate = True
                        except ValueError:
                            p_start = None

            if p_start is None:
                if has_comuniate_round and (not norm_eq or norm_eq in comuniate_teams_present):
                    # Team HAS a Comuniate preview for this round and player is absent from predicted XI:
                    p_start = 0.24 * rec_st_rate + 0.06
                elif n_apps > 0.0:
                    p_start = 0.65 * rec_st_rate + 0.35 * min(0.90, max(0.05, precio / 6_000_000.0))
                else:
                    p_start = min(0.85, max(0.05, (precio - 250_000.0) / 4_500_000.0))

            p_start = min(1.0, max(0.0, float(p_start)))
            if is_duda:
                p_start *= 0.72
            eff_p_start = _calibrate_effective_p_start(p_start, from_comuniate and not is_duda)

            if n_apps > 0.0:
                base_h = 0.70 * rec_st_rate + 0.30 * min(0.95, max(0.08, precio / 6_000_000.0))
                p_start_healthy = min(0.98, max(0.05, max(p_start if is_avail else 0.0, base_h)))
            else:
                p_start_healthy = min(0.92, max(0.05, max(p_start if is_avail else 0.0, (precio - 250_000.0) / 4_500_000.0)))

            p_sub_healthy = 0.0 if nat_pos == "GK" else rec_sub_rate * min(1.0, max(0.25, precio / 2_500_000.0))
            xp_healthy = min(13.0, max(0.5, p_start_healthy * exp_pts_if_start + (1.0 - p_start_healthy) * p_sub_healthy * exp_pts_if_sub))
            if is_warned:
                # 4-yellow card suspension risk slightly discounts multi-round reliability (~1 missed match over next ~6)
                xp_healthy *= 0.94

            vl_str = ",".join(sorted(valid_lines))
            out_pid.append(pid)
            out_nombre.append(nombre)
            out_equipo.append(equipo)
            out_nat_pos.append(nat_pos)
            out_valid_lines.append(vl_str)
            out_is_avail.append(is_avail)
            out_estado.append(estado)
            out_p_start_h.append(round(p_start_healthy, 4))
            out_xp_h.append(round(xp_healthy, 4))

            # Split-round & postponed guard: if target_jornada has a schedule and this team has NO fixture, xP = 0.0!
            no_fixture_this_round = (
                bool(norm_eq)
                and (
                    norm_eq in postponed_teams
                    or (has_round_schedule and norm_eq not in team_match_ctx)
                )
            )
            if not is_avail or no_fixture_this_round:
                out_p_start.append(0.0)
                out_mm.append(0.0 if no_fixture_this_round else 1.0)
                out_xp_base.append(0.0)
                out_xp_gk.append(0.0)
                out_xp_df.append(0.0)
                out_xp_mf.append(0.0)
                out_xp_fw.append(0.0)
                out_xp_best.append(0.0)
                out_best_line.append(nat_pos)
                continue

            # Matchup context (corrected GK away bonus + causal opponent conceded by position)
            is_home, win_prob, xg_for, xg_against, rival_norm, _ = team_match_ctx.get(
                norm_eq, (True, 0.38, 1.25, 1.25, "", False)
            )
            clean_sheet_prob = float(np.exp(-max(0.3, xg_against)))
            opp_factor = opp_conceded_ratio.get((rival_norm, nat_pos), 1.0) if rival_norm else 1.0
            # Softly blend opponent conceded factor (±8% max)
            opp_adj = 1.0 + 0.45 * (opp_factor - 1.0)

            if nat_pos == "GK":
                # Verified empirically on 4,883 scoreID=5 games: Away GKs average 5.22 pts vs Home GKs 3.68 pts (+42% saves!)
                home_adj = 0.93 if is_home else 1.07
                save_vol_adj = 0.06 * min(1.8, xg_against) - 0.05 * max(0.0, xg_against - 1.8)
                match_mult = home_adj * (0.93 + 0.10 * clean_sheet_prob + save_vol_adj) * opp_adj
            elif nat_pos == "DF":
                home_adj = 1.05 if is_home else 0.96
                match_mult = home_adj * (0.88 + 0.22 * win_prob + 0.20 * (clean_sheet_prob - 0.28)) * opp_adj
            elif nat_pos == "FW":
                home_adj = 1.05 if is_home else 0.96
                match_mult = home_adj * (0.86 + 0.18 * win_prob + 0.15 * (xg_for - 1.25)) * opp_adj
            else:
                home_adj = 1.05 if is_home else 0.96
                match_mult = home_adj * (0.86 + 0.20 * win_prob + 0.12 * (xg_for - 1.25)) * opp_adj
            match_mult = min(1.28, max(0.76, float(match_mult)))

            raw_xp = (eff_p_start * exp_pts_if_start + (1.0 - eff_p_start) * p_sub_healthy * exp_pts_if_sub) * match_mult
            if self._cal_fitted_n >= 40:
                raw_xp = self._cal_slope * raw_xp + self._cal_intercept
            raw_xp = min(13.5, max(0.0, float(raw_xp)))

            default_g90 = default_g90_map.get(nat_pos, 0.08)
            g90_eff = g90_hist if n_apps > 0.0 else default_g90
            g90 = 0.6 * g90_eff + 0.4 * default_g90 * min(1.8, max(0.4, precio / 3_500_000.0))
            exp_mins_frac = p_start * 0.88 + (1.0 - p_start) * p_sub_healthy * 0.28
            exp_goals = g90 * exp_mins_frac * (xg_for / 1.25)

            line_xps = {"GK": 0.0, "DF": 0.0, "MF": 0.0, "FW": 0.0}
            best_line = nat_pos
            best_val = -1.0
            nat_goal_b = GOAL_BONUS_BY_LINE[nat_pos]
            # Canonical deterministic order: natural position first on exact ties, then GK/DF/MF/FW
            ordered_valid = ([nat_pos] if nat_pos in valid_lines else []) + [
                ln for ln in ("GK", "DF", "MF", "FW") if ln in valid_lines and ln != nat_pos
            ]
            for ln in ordered_valid:
                # Signed goal bonus differential: playing deeper adds +1/+2 pts/goal, playing forward costs -1/-2 pts/goal
                goal_diff_bonus = (GOAL_BONUS_BY_LINE[ln] - nat_goal_b) * exp_goals
                if self.bonus_clean_sheet:
                    if ln == "DF" and nat_pos in ("MF", "FW"):
                        cs_bonus = 0.35 * clean_sheet_prob * p_start
                    elif nat_pos == "DF" and ln in ("MF", "FW"):
                        cs_bonus = -0.35 * clean_sheet_prob * p_start
                    else:
                        cs_bonus = 0.0
                else:
                    cs_bonus = 0.0
                val = round(max(0.0, raw_xp + goal_diff_bonus + cs_bonus), 4)
                line_xps[ln] = val
                if val > best_val:
                    best_val = val
                    best_line = ln

            out_p_start.append(round(p_start, 4))
            out_mm.append(round(match_mult, 4))
            out_xp_base.append(round(raw_xp, 4))
            out_xp_gk.append(line_xps["GK"])
            out_xp_df.append(line_xps["DF"])
            out_xp_mf.append(line_xps["MF"])
            out_xp_fw.append(line_xps["FW"])
            out_xp_best.append(round(max(0.0, best_val), 4))
            out_best_line.append(best_line)

        return pd.DataFrame({
            "player_id": out_pid,
            "nombre": out_nombre,
            "equipo": out_equipo,
            "natural_pos": out_nat_pos,
            "valid_lines": out_valid_lines,
            "is_available": out_is_avail,
            "estado": out_estado,
            "p_start": out_p_start,
            "p_start_healthy": out_p_start_h,
            "xp_healthy": out_xp_h,
            "match_multiplier": out_mm,
            "xp_base": out_xp_base,
            "xp_GK": out_xp_gk,
            "xp_DF": out_xp_df,
            "xp_MF": out_xp_mf,
            "xp_FW": out_xp_fw,
            "xp_best": out_xp_best,
            "best_line": out_best_line,
        })

    def fit_causal_calibrator(
        self,
        preds: np.ndarray,
        actuals: np.ndarray,
        ridge_lambda: float = 120.0,
    ) -> Tuple[float, float]:
        """
        Fits a bounded Ridge linear calibrator (`y_cal = slope * y_raw + intercept`)
        strictly on past out-of-sample predictions vs actual points, shrunk cleanly toward
        `(slope=1.0, intercept=0.0)` so small samples never overfit while removing systematic
        Optimizer's Curse bias in high-xP buckets.
        """
        x = np.asarray(preds, dtype=float)
        y = np.asarray(actuals, dtype=float)
        mask = np.isfinite(x) & np.isfinite(y)
        x = x[mask]
        y = y[mask]
        n = len(x)
        if n < 40:
            self._cal_slope, self._cal_intercept, self._cal_fitted_n = 1.0, 0.0, n
            return 1.0, 0.0
        xm = float(np.mean(x))
        ym = float(np.mean(y))
        dx = x - xm
        dy = y - ym
        # Ridge shrinkage of slope toward 1.0
        var_x = float(np.dot(dx, dx))
        cov_xy = float(np.dot(dx, dy))
        slope = (cov_xy + ridge_lambda * 1.0) / max(1e-6, var_x + ridge_lambda)
        slope = float(np.clip(slope, 0.65, 1.20))
        intercept = float(np.clip(ym - slope * xm, -1.2, 1.2))
        self._cal_slope = round(slope, 4)
        self._cal_intercept = round(intercept, 4)
        self._cal_fitted_n = n
        return self._cal_slope, self._cal_intercept
