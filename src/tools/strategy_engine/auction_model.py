"""
Empirical Second-Price & First-Price Auction Bidding Model (`AuctionBidModel`)
==============================================================================
Trained causally (`fecha < current_date`) on `Pujas_Historico` (1,702 real league
bids) and rival liquidity (`Historico_Equipos_Diario`).

Key Empirical Insight from AZ Finance:
- #1 Birra München (+28.92M€ trading alpha) won 144 auctions with a median
  overbid of ONLY +0.44%, whereas bottom managers overbid +19% to +36%.
- Strategy:
  1. Speculative / Momentum Flips: Bid +0.35%..+1.2% (+10k..+45k € non-round jitter)
     to capture uncontested appreciations with zero Winner's Curse.
  2. Structural Starting-XI Upgrades: Optimize expected first-price surplus
     `max_b P(b > RivalMaxBid) * (IntrinsicValuation - b)` using empirical
     overbid quantiles conditioned on player tier, daily price surge, and
     league-wide rival purchasing power.
"""

from typing import Dict, Any, Optional
import numpy as np
import pandas as pd


def _weighted_quantile(values: np.ndarray, q: float, weights: np.ndarray) -> float:
    """Computes weighted quantile in [0, 1] using linear interpolation over cumulative weights."""
    v = np.asarray(values, dtype=float)
    w = np.asarray(weights, dtype=float)
    if len(v) == 0:
        return 0.0
    if len(v) == 1 or np.sum(w) <= 0:
        return float(np.quantile(v, q))
    order = np.argsort(v)
    v_s = v[order]
    w_s = np.maximum(0.0, w[order])
    cdf = np.cumsum(w_s)
    cdf = (cdf - 0.5 * w_s) / max(1e-12, float(cdf[-1]))
    return float(np.interp(float(q), cdf, v_s))


class AuctionBidModel:
    """Causal auction competition & optimal bid shading estimator."""

    def __init__(self):
        # Default Bayesian priors (active on Day 1 before historical bids accumulate)
        self.tier_quantiles: Dict[str, Dict[str, float]] = {
            "micro_low_mom": {"p_contested": 0.18, "q50": 0.004, "q75": 0.025, "q90": 0.065},
            "micro_high_mom": {"p_contested": 0.45, "q50": 0.025, "q75": 0.075, "q90": 0.145},
            "mid_low_mom": {"p_contested": 0.22, "q50": 0.006, "q75": 0.030, "q90": 0.070},
            "mid_high_mom": {"p_contested": 0.52, "q50": 0.032, "q75": 0.080, "q90": 0.140},
            "star_low_mom": {"p_contested": 0.30, "q50": 0.010, "q75": 0.038, "q90": 0.075},
            "star_high_mom": {"p_contested": 0.62, "q50": 0.038, "q75": 0.085, "q90": 0.135},
        }
        # Conditional overbid quantiles by exact rival bidder count (fitted causally in fit_causal)
        self.competition_quantiles: Dict[str, Dict[str, Dict[str, float]]] = {
            "micro": {
                "0_rivals": {"q50": 0.004, "q75": 0.015, "q90": 0.035},
                "1_rival": {"q50": 0.060, "q75": 0.115, "q90": 0.190},
                "2plus_rivals": {"q50": 0.160, "q75": 0.260, "q90": 0.350},
            },
            "mid": {
                "0_rivals": {"q50": 0.004, "q75": 0.014, "q90": 0.032},
                "1_rival": {"q50": 0.065, "q75": 0.120, "q90": 0.185},
                "2plus_rivals": {"q50": 0.150, "q75": 0.240, "q90": 0.330},
            },
            "star": {
                "0_rivals": {"q50": 0.005, "q75": 0.016, "q90": 0.035},
                "1_rival": {"q50": 0.055, "q75": 0.105, "q90": 0.165},
                "2plus_rivals": {"q50": 0.125, "q75": 0.205, "q90": 0.290},
            },
        }
        self.baseline_league_max_bid: float = 30_000_000.0
        self.n_fitted_auctions: int = 0

    @staticmethod
    def _classify_bucket(price: float, subida_24h: float) -> str:
        high_mom = (subida_24h >= 60_000) or (price > 0 and (subida_24h / price) >= 0.035)
        if price < 2_000_000:
            tier = "micro"
        elif price < 7_000_000:
            tier = "mid"
        else:
            tier = "star"
        return f"{tier}_{'high_mom' if high_mom else 'low_mom'}"

    def fit_causal(
        self,
        df_bids_past: Optional[pd.DataFrame],
        df_managers_today: Optional[pd.DataFrame] = None,
        recency_halflife_days: float = 25.0,
    ) -> None:
        """
        Fits empirical winning overbid quantiles strictly on past auctions with exponential
        recency decay (`halflife = 25 days`) so competition quantiles adapt rapidly to
        mid-season scarcity regimes instead of staying anchored to August auctions.
        """
        if df_bids_past is None or df_bids_past.empty:
            return

        df = df_bids_past.copy()
        wins = df[df["gano_subasta"].astype(str).str.upper().isin(["SÍ", "SI", "TRUE", "1"])].copy()
        if len(wins) < 12:
            return

        wins["precio_mercado_dia"] = pd.to_numeric(wins["precio_mercado_dia"], errors="coerce").fillna(0.0)
        wins["sobrepuja_pct"] = pd.to_numeric(wins["sobrepuja_pct"], errors="coerce").fillna(0.0) / 100.0
        wins["num_pujadores_subasta"] = pd.to_numeric(wins["num_pujadores_subasta"], errors="coerce").fillna(1.0)
        wins = wins[wins["precio_mercado_dia"] > 0].copy()
        if wins.empty:
            return
        self.n_fitted_auctions = len(wins)

        # Compute exponential recency weights from auction date (fallback uniform if date absent)
        hl = max(5.0, float(recency_halflife_days))
        if "fecha" in wins.columns:
            dt_s = pd.to_datetime(wins["fecha"], errors="coerce")
            if dt_s.notna().any():
                max_dt = dt_s.max()
                days_ago = (max_dt - dt_s).dt.days.fillna(hl).clip(lower=0.0).to_numpy(dtype=float)
                wins["_rec_w"] = np.power(0.5, days_ago / hl)
            else:
                wins["_rec_w"] = 1.0
        else:
            wins["_rec_w"] = 1.0

        for tier_name, (lo, hi) in [("micro", (0, 2_000_000)), ("mid", (2_000_000, 7_000_000)), ("star", (7_000_000, 1e12))]:
            sub = wins[(wins["precio_mercado_dia"] >= lo) & (wins["precio_mercado_dia"] < hi)]
            if len(sub) < 8:
                continue
            contested_mask = sub["num_pujadores_subasta"] >= 2
            uncontested_mask = ~contested_mask
            sub_w = sub["_rec_w"].to_numpy(dtype=float)
            w_cont_rate = float(np.average(contested_mask.astype(float).to_numpy(), weights=sub_w)) if np.sum(sub_w) > 0 else float(contested_mask.mean())

            for mom_tag, mask_sub in [("low_mom", uncontested_mask), ("high_mom", contested_mask)]:
                key = f"{tier_name}_{mom_tag}"
                grp = sub[mask_sub] if mask_sub.sum() >= 4 else sub
                overbids = np.clip(grp["sobrepuja_pct"].to_numpy(dtype=float), -0.05, 0.50)
                w_grp = grp["_rec_w"].to_numpy(dtype=float)
                eff_n = float(np.sum(w_grp))
                prior = self.tier_quantiles[key]
                w_emp = min(0.80, eff_n / 18.0)
                p_cont = w_cont_rate if mom_tag == "high_mom" else (w_cont_rate * 0.5)
                self.tier_quantiles[key] = {
                    "p_contested": round(w_emp * p_cont + (1 - w_emp) * prior["p_contested"], 4),
                    "q50": round(w_emp * _weighted_quantile(overbids, 0.50, w_grp) + (1 - w_emp) * prior["q50"], 4),
                    "q75": round(w_emp * _weighted_quantile(overbids, 0.75, w_grp) + (1 - w_emp) * prior["q75"], 4),
                    "q90": round(w_emp * _weighted_quantile(overbids, 0.88, w_grp) + (1 - w_emp) * prior["q90"], 4),
                }

            for comp_tag, comp_mask, clip_hi in [
                ("0_rivals", sub["num_pujadores_subasta"] <= 1, 0.08),
                ("1_rival", sub["num_pujadores_subasta"] == 2, 0.42),
                ("2plus_rivals", sub["num_pujadores_subasta"] >= 3, 0.55),
            ]:
                grp_c = sub[comp_mask]
                if len(grp_c) < 4:
                    continue
                ov_c = np.clip(grp_c["sobrepuja_pct"].to_numpy(dtype=float), -0.02, clip_hi)
                w_gc = grp_c["_rec_w"].to_numpy(dtype=float)
                eff_nc = float(np.sum(w_gc))
                pr_c = self.competition_quantiles[tier_name][comp_tag]
                w_c = min(0.82, eff_nc / 16.0)
                self.competition_quantiles[tier_name][comp_tag] = {
                    "q50": round(w_c * _weighted_quantile(ov_c, 0.50, w_gc) + (1 - w_c) * pr_c["q50"], 4),
                    "q75": round(w_c * _weighted_quantile(ov_c, 0.75, w_gc) + (1 - w_c) * pr_c["q75"], 4),
                    "q90": round(w_c * _weighted_quantile(ov_c, 0.88, w_gc) + (1 - w_c) * pr_c["q90"], 4),
                }

        if df_managers_today is not None and not df_managers_today.empty and "max_puja_disponible" in df_managers_today.columns:
            mp = pd.to_numeric(df_managers_today["max_puja_disponible"], errors="coerce").dropna()
            if len(mp) > 0:
                self.baseline_league_max_bid = float(mp.median())

    def compute_optimal_bid(
        self,
        player_id: int,
        market_price: float,
        asking_price: float,
        subida_24h: float,
        efr_72h: float,
        delta_xp_xi: float,
        p_start: float,
        seller_is_rival: bool = False,
        rival_seller_in_debt: bool = False,
        league_median_max_bid: Optional[float] = None,
        idle_cash_eur: float = 0.0,
        xp_point_value_eur: float = 60_000.0,
        points_weight: float = 1.0,
        speculation_weight: float = 1.0,
        efr_weight: float = 1.0,
        min_efr_trigger: float = 40_000.0,
        core_bid_aggression: float = 1.0,
        spec_bid_aggression: float = 1.0,
        xp_horizon_rounds: float = 7.5,
        overbid_cap_mult: float = 1.0,
        p_start_floor_delta: float = 0.0,
        live_rival_bids: Optional[int] = None,
        is_pre_close_snipe: bool = False,
    ) -> Dict[str, Any]:
        """
        Computes the exact optimal bid in EUR, intrinsic valuation, and win probability.

        Wired across archetype weights (`efr_weight`, `min_efr_trigger`, `core_bid_aggression`,
        `spec_bid_aggression`, `xp_horizon_rounds`), causal macro/lifecycle regimes (`xp_point_value_eur`,
        `points_weight`, `speculation_weight`), and standings posture (`overbid_cap_mult`, `p_start_floor_delta`).
        """
        vm = float(max(150_000.0, market_price))
        ask = float(max(150_000.0, asking_price if asking_price > 0 else vm))

        # 1. Compute Intrinsic Economic Valuation (Capital EFR + Fantasy XI Points):
        raw_efr = float(efr_72h)
        if raw_efr >= 0.0:
            expected_5d_gain = raw_efr * 1.45 * float(efr_weight) * float(speculation_weight)
        else:
            # Asymmetric depreciation penalty: falling assets destroy short-term liquidity even if XI-eligible
            expected_5d_gain = max(-0.18 * vm, raw_efr * 1.35)
        idle_boost = 1.0 + float(np.clip((float(idle_cash_eur) - 5_000_000.0) / 8_000_000.0, 0.0, 3.5))
        eff_p_start_floor = float(np.clip(0.60 + float(p_start_floor_delta), 0.45, 0.80))
        min_delta = 0.40 if idle_boost <= 1.0 else 0.25
        is_xi_upgrade = (delta_xp_xi >= min_delta) and (p_start >= eff_p_start_floor)

        base_h = float(xp_horizon_rounds)
        horizon_rounds = base_h if p_start >= 0.80 else (base_h * 0.67 if p_start >= 0.70 else min(3.0, base_h * 0.35))
        points_eur_value = (
            max(0.0, float(delta_xp_xi))
            * horizon_rounds
            * float(xp_point_value_eur)
            * idle_boost
            * float(points_weight)
            * float(core_bid_aggression)
            if is_xi_upgrade
            else 0.0
        )

        intrinsic_value = max(0.0, vm + expected_5d_gain + points_eur_value)
        is_materially_falling = (float(subida_24h) <= -20_000.0 and raw_efr <= -50_000.0)

        # Anti-tie deterministic jitter (based on player_id so backtest is 100% deterministic!)
        jitter = 1_300 + (int(player_id) % 7) * 600  # +1,300 .. +4,900 €

        # 2. Rival Listing Negotiation Asymmetry
        # Enforce the same disciplined VM overbid ceiling as Computer auctions (never bid 2x VM on
        # a rival's "6.66M / 7.77M" showcase price, which would also lock Biwenger maxBid credit!)
        if seller_is_rival:
            if is_materially_falling and (float(delta_xp_xi) < 1.30 or float(p_start) < 0.85):
                return {
                    "should_bid": False,
                    "bid_amount": 0,
                    "intrinsic_value": round(intrinsic_value),
                    "expected_surplus": 0.0,
                    "regime": "SKIP_FALLING_RIVAL",
                    "win_prob_est": 0.0,
                }
            rival_overbid_cap = float(np.clip(0.18 * float(overbid_cap_mult) * float(core_bid_aggression), 0.12, 0.30))
            if is_materially_falling:
                rival_overbid_cap = min(rival_overbid_cap, 0.05)
            elif float(subida_24h) <= 15_000.0 and float(delta_xp_xi) < 1.35:
                # Cap overpays to direct rivals on flat/stagnant non-elite upgrades (avoid +25% rival transfers)
                rival_overbid_cap = min(rival_overbid_cap, 0.12)
            max_rational_rival_bid = min(intrinsic_value * 0.96, vm * (1.0 + rival_overbid_cap))
            effective_floor = max(vm, ask)

            # Skip troll/showcase prices far above rational value, or bids too low for seller to consider
            if ask > max_rational_rival_bid * 1.18 or max_rational_rival_bid < vm:
                return {
                    "should_bid": False,
                    "bid_amount": 0,
                    "intrinsic_value": round(intrinsic_value),
                    "expected_surplus": 0.0,
                    "regime": "SKIP_OVERPRICED_RIVAL",
                    "win_prob_est": 0.0,
                }
            if rival_seller_in_debt:
                raw_target = min(effective_floor, max(vm, ask * 0.95)) + jitter
            else:
                raw_target = min(effective_floor, max_rational_rival_bid)
            target_bid = int(round(max(vm, min(raw_target, max_rational_rival_bid))))
            if target_bid < ask * 0.85:
                return {
                    "should_bid": False,
                    "bid_amount": 0,
                    "intrinsic_value": round(intrinsic_value),
                    "expected_surplus": 0.0,
                    "regime": "SKIP_OVERPRICED_RIVAL",
                    "win_prob_est": 0.0,
                }
            surplus = intrinsic_value - target_bid
            return {
                "should_bid": surplus >= 45_000,
                "bid_amount": target_bid,
                "intrinsic_value": round(intrinsic_value),
                "expected_surplus": round(surplus),
                "regime": "RIVAL_DISTRESSED_ARB" if rival_seller_in_debt else "RIVAL_DIRECT",
                "win_prob_est": 0.65 if rival_seller_in_debt else 0.45,
            }

        # 3. Computer (`Mercado`) First-Price Sealed Auction
        bucket = self._classify_bucket(vm, subida_24h)
        tier_name = bucket.split("_", 1)[0]
        is_high_mom = bucket.endswith("high_mom")
        q = self.tier_quantiles[bucket]
        has_live_rivals = (live_rival_bids is not None)
        rivals_cnt = max(0, int(live_rival_bids)) if has_live_rivals else -1

        # Liquidity inflation factor when rivals are flush with cash
        liq_ratio = 1.0
        if league_median_max_bid and self.baseline_league_max_bid > 0:
            liq_ratio = float(np.clip(league_median_max_bid / 25_000_000.0, 0.80, 1.25))

        if not is_xi_upgrade:
            # REGIME S: Pure Speculative / Momentum Flip ("Birra München +0.44% Doctrine")
            eff_efr_hurdle = max(15_000.0, float(min_efr_trigger) / max(0.70, float(speculation_weight) * float(spec_bid_aggression)))
            if efr_72h < eff_efr_hurdle and (efr_72h / vm) < 0.036:
                return {
                    "should_bid": False,
                    "bid_amount": 0,
                    "intrinsic_value": round(intrinsic_value),
                    "expected_surplus": 0.0,
                    "regime": "SKIP_LOW_EDGE",
                    "win_prob_est": 0.0,
                }
            max_allowed = int(round(vm + float(efr_72h) * 0.65 * float(efr_weight) * float(overbid_cap_mult)))

            if has_live_rivals and rivals_cnt == 0:
                # 0 rivals minutes before close: bid surgical VM + jitter (zero wasted overpay!)
                bid_amt = int(round(max(ask, vm) + jitter))
                if bid_amt > max_allowed:
                    return {
                        "should_bid": False,
                        "bid_amount": 0,
                        "intrinsic_value": round(intrinsic_value),
                        "expected_surplus": 0.0,
                        "regime": "SKIP_THIN_MARGIN",
                        "win_prob_est": 0.0,
                    }
                win_p = 0.86 if is_high_mom else 0.92
                return {
                    "should_bid": True,
                    "bid_amount": bid_amt,
                    "intrinsic_value": round(intrinsic_value),
                    "expected_surplus": round((intrinsic_value - bid_amt) * win_p),
                    "regime": "SPECULATIVE_FLIP",
                    "win_prob_est": round(win_p, 3),
                }

            if has_live_rivals and rivals_cnt >= 1:
                # Contested speculative flip: skip unless 72h EFR comfortably beats expected rival bid
                comp_tag = "1_rival" if rivals_cnt == 1 else "2plus_rivals"
                comp_q = self.competition_quantiles[tier_name][comp_tag]
                needed_over = vm * max(0.015, comp_q["q50"] * liq_ratio)
                bid_amt = int(round(max(ask + 5_000, vm + needed_over) + jitter))
                if bid_amt > max_allowed or (intrinsic_value - bid_amt) < 35_000:
                    return {
                        "should_bid": False,
                        "bid_amount": 0,
                        "intrinsic_value": round(intrinsic_value),
                        "expected_surplus": 0.0,
                        "regime": "SKIP_CONTESTED_SPEC",
                        "win_prob_est": 0.0,
                    }
                win_p = 0.52 if rivals_cnt == 1 else 0.42
                return {
                    "should_bid": True,
                    "bid_amount": bid_amt,
                    "intrinsic_value": round(intrinsic_value),
                    "expected_surplus": round((intrinsic_value - bid_amt) * win_p),
                    "regime": "SPECULATIVE_FLIP",
                    "win_prob_est": round(win_p, 3),
                }

            if float(subida_24h) >= 120_000.0 or float(efr_72h) >= 250_000.0:
                # High-velocity appreciation rockets (e.g. +210k/d): scale speculative ceiling with EFR instead of capping at 1.5% VM
                spec_premium = min(
                    max(vm * 0.015, float(efr_72h) * 0.45) * liq_ratio * float(spec_bid_aggression),
                    float(efr_72h) * 0.52 * float(spec_bid_aggression),
                )
            else:
                spec_premium = min(
                    vm * 0.015 * liq_ratio * float(spec_bid_aggression),
                    max(10_000.0, float(efr_72h) * 0.22 * float(spec_bid_aggression)),
                )
            if is_pre_close_snipe:
                spec_premium *= 0.85
            bid_amt = int(round(max(ask + 5_000, vm + spec_premium) + jitter))
            if bid_amt > max_allowed:
                return {
                    "should_bid": False,
                    "bid_amount": 0,
                    "intrinsic_value": round(intrinsic_value),
                    "expected_surplus": 0.0,
                    "regime": "SKIP_THIN_MARGIN",
                    "win_prob_est": 0.0,
                }
            eff_p_cont = q["p_contested"] * (0.88 if is_pre_close_snipe else 1.0)
            win_p = 1.0 - eff_p_cont * 0.72
            return {
                "should_bid": True,
                "bid_amount": bid_amt,
                "intrinsic_value": round(intrinsic_value),
                "expected_surplus": round((intrinsic_value - bid_amt) * win_p),
                "regime": "SPECULATIVE_FLIP",
                "win_prob_est": round(win_p, 3),
            }

        # REGIME C: Structural Starting-XI Upgrade -> Grid search optimal bid shading b*
        is_falling_asset = (float(subida_24h) <= 0.0 and raw_efr < 0.0)
        if is_falling_asset:
            # Rivals rarely contest depreciating assets; cap overbid tightly so we never overpay on falling prices
            base_cap = 0.055 if (delta_xp_xi >= 1.5 and p_start >= 0.85) else 0.025
            hard_cap_pct = float(np.clip(base_cap * float(overbid_cap_mult), 0.015, 0.065))
        else:
            if delta_xp_xi >= 1.15 and p_start >= 0.80 and (subida_24h >= 40_000 or vm >= 4_500_000) and idle_boost >= 1.5:
                base_cap = 0.22
            elif subida_24h >= 100_000 and p_start >= 0.80:
                base_cap = 0.18
            elif vm < 3_500_000 and subida_24h < 30_000 and delta_xp_xi < 1.35:
                # Low/mid flat-momentum bench/patch upgrades are rarely heavily contested
                base_cap = 0.045
            elif idle_boost >= 1.8 and (subida_24h >= 20_000 or delta_xp_xi >= 1.15):
                base_cap = 0.16
            else:
                base_cap = 0.12 if subida_24h >= 20_000 else 0.075
            hard_cap_pct = float(np.clip(base_cap * float(overbid_cap_mult) * float(core_bid_aggression), 0.025, 0.30))
        max_bid_cap = min(intrinsic_value - 40_000.0, vm * (1.0 + hard_cap_pct))
        if max_bid_cap < ask:
            return {
                "should_bid": False,
                "bid_amount": 0,
                "intrinsic_value": round(intrinsic_value),
                "expected_surplus": 0.0,
                "regime": "SKIP_CAP_EXCEEDED",
                "win_prob_est": 0.0,
            }

        # Piecewise smooth CDF of rival max bid conditioned on live rival count (or causal prior)
        if has_live_rivals and rivals_cnt == 0:
            # 0 rivals observed minutes before close: tiny residual last-minute snipe risk only
            p_residual = 0.14 if is_high_mom else 0.08
            p_uncontested = 1.0 - p_residual
            comp_q = self.competition_quantiles[tier_name]["1_rival"]
            q50 = max(0.004, comp_q["q50"] * liq_ratio * 0.60)
            q75 = max(q50 + 0.01, comp_q["q75"] * liq_ratio * 0.65)
            q90 = max(q75 + 0.02, comp_q["q90"] * liq_ratio * 0.70)
            # Cap uncontested pre-close XI overpay tightly so we never burn cash against ghosts
            max_bid_cap = min(max_bid_cap, vm * 1.025)
            grid_lo = max(0.0, (ask - vm) / vm)
        elif has_live_rivals and rivals_cnt >= 1:
            p_uncontested = 0.0
            comp_tag = "1_rival" if rivals_cnt == 1 else "2plus_rivals"
            comp_q = self.competition_quantiles[tier_name][comp_tag]
            q50 = max(0.008, comp_q["q50"] * liq_ratio)
            q75 = max(q50 + 0.015, comp_q["q75"] * liq_ratio)
            q90 = max(q75 + 0.025, comp_q["q90"] * liq_ratio)
            grid_lo = max(0.002, (ask - vm) / vm)
        else:
            q50 = max(0.003, q["q50"] * liq_ratio)
            q75 = max(q50 + 0.01, q["q75"] * liq_ratio)
            q90 = max(q75 + 0.02, q["q90"] * liq_ratio)
            eff_p_cont = q["p_contested"] * (0.88 if is_pre_close_snipe else 1.0)
            p_uncontested = 1.0 - eff_p_cont
            grid_lo = max(0.002, (ask - vm) / vm)

        def _win_prob(over_pct: float) -> float:
            if over_pct < 0:
                return 0.0
            if over_pct <= q50:
                cdf_c = 0.50 * (over_pct / max(q50, 1e-4))
            elif over_pct <= q75:
                cdf_c = 0.50 + 0.25 * ((over_pct - q50) / max(q75 - q50, 1e-4))
            elif over_pct <= q90:
                cdf_c = 0.75 + 0.15 * ((over_pct - q75) / max(q90 - q75, 1e-4))
            else:
                cdf_c = min(0.98, 0.90 + 0.08 * (1.0 - np.exp(-(over_pct - q90) / 0.05)))
            return float(p_uncontested + (1.0 - p_uncontested) * cdf_c)

        grid_hi = max(grid_lo, (max_bid_cap - vm) / vm)
        grid_pcts = np.linspace(grid_lo, grid_hi, 25)
        best_ev = -1.0
        best_b = ask + jitter
        best_wp = 0.5
        for gp in grid_pcts:
            cand_b = vm * (1.0 + gp) + jitter
            if cand_b < ask or cand_b > max_bid_cap + jitter:
                continue
            wp = _win_prob(gp)
            ev = wp * (intrinsic_value - cand_b)
            if ev > best_ev:
                best_ev = ev
                best_b = cand_b
                best_wp = wp

        bid_final = int(round(best_b))
        return {
            "should_bid": best_ev >= 40_000,
            "bid_amount": bid_final,
            "intrinsic_value": round(intrinsic_value),
            "expected_surplus": round(max(0.0, best_ev)),
            "regime": "CORE_XI_UPGRADE",
            "win_prob_est": round(best_wp, 3),
        }

    @staticmethod
    def _compute_contested_floor_bids(
        player_id: int,
        market_price: float,
        asking_price: float,
        efr_72h: float,
        intrinsic_value: float,
        regime_0: str,
        bid_0: int,
        bid_1: int,
        bid_2p: int,
        efr_weight: float = 1.0,
        overbid_cap_mult: float = 1.0,
    ) -> tuple[int, int]:
        """
        Computes prudent Pass-2 'free-option' floor bids (`floor_1`, `floor_2p`) for contested
        rungs whose primary Pass-1 bid was 0 (`SKIP`).
        Returns `(floor_1, floor_2p)` where each entry is 0 when the corresponding Pass-1 rung is
        already positive or when no strictly profitable floor exists.
        """
        if bid_0 <= 0:
            return 0, 0

        vm = float(max(150_000.0, market_price))
        ask = float(max(150_000.0, asking_price if asking_price > 0 else vm))
        iv = float(intrinsic_value or 0.0)
        reg = str(regime_0 or "").strip().upper()
        floor_1 = 0
        floor_2p = 0

        if reg == "SPECULATIVE_FLIP":
            efr = float(efr_72h or 0.0)
            if efr <= 0.0:
                return 0, 0
            jitter = 1_300 + (int(player_id) % 7) * 600
            max_allowed = int(round(vm + efr * 0.65 * float(efr_weight) * float(overbid_cap_mult)))
            hard_ceiling = min(max_allowed, int(round(iv - 35_000.0)))
            if hard_ceiling < bid_0:
                return 0, 0
            prudent_raw = int(round(max(ask, vm) + min(efr * 0.45, vm * 0.035) + jitter))
            prudent_capped = max(int(bid_0), min(prudent_raw, hard_ceiling))
            if bid_1 <= 0:
                floor_1 = int(prudent_capped)
            if bid_2p <= 0:
                if bid_1 > 0:
                    floor_2p = int(max(int(bid_0), min(int(bid_1), hard_ceiling)))
                else:
                    floor_2p = int(prudent_capped)
            return floor_1, floor_2p

        if reg == "CORE_XI_UPGRADE":
            if bid_1 <= 0 and (iv - float(bid_0)) >= 40_000.0:
                floor_1 = int(bid_0)
            if bid_2p <= 0:
                if bid_1 > 0 and (iv - float(bid_1)) >= 40_000.0:
                    floor_2p = int(bid_1)
                elif (iv - float(bid_0)) >= 40_000.0:
                    floor_2p = int(bid_0)
            return floor_1, floor_2p

        return 0, 0

    def compute_bid_ladder(self, **kwargs) -> Dict[str, Any]:
        """
        Pre-computes the complete conditional bid ladder (`0_rivals`, `1_rival`, `2plus_rivals`, `blind`)
        plus prudent Pass-2 contested floor bids (`floor_bid_1_rival`, `floor_bid_2plus_rivals`)
        for staging a Computer ('Mercado') player in `Pujas_Recamara`.
        """
        base_kw = {k: v for k, v in kwargs.items() if k not in ("live_rival_bids", "is_pre_close_snipe")}
        ev_0 = self.compute_optimal_bid(**base_kw, live_rival_bids=0, is_pre_close_snipe=True)
        ev_1 = self.compute_optimal_bid(**base_kw, live_rival_bids=1, is_pre_close_snipe=True)
        ev_2p = self.compute_optimal_bid(**base_kw, live_rival_bids=2, is_pre_close_snipe=True)
        ev_blind = self.compute_optimal_bid(**base_kw, live_rival_bids=None, is_pre_close_snipe=True)

        b0 = int(ev_0["bid_amount"]) if ev_0["should_bid"] else 0
        b1 = int(ev_1["bid_amount"]) if ev_1["should_bid"] else 0
        b2p = int(ev_2p["bid_amount"]) if ev_2p["should_bid"] else 0
        bb = int(ev_blind["bid_amount"]) if ev_blind["should_bid"] else 0

        floor_1, floor_2p = self._compute_contested_floor_bids(
            player_id=int(base_kw.get("player_id") or 0),
            market_price=float(base_kw.get("market_price") or 0.0),
            asking_price=float(base_kw.get("asking_price") or 0.0),
            efr_72h=float(base_kw.get("efr_72h") or 0.0),
            intrinsic_value=float(ev_0.get("intrinsic_value") or ev_blind.get("intrinsic_value") or 0.0),
            regime_0=str(ev_0.get("regime") or ev_blind.get("regime") or ""),
            bid_0=b0,
            bid_1=b1,
            bid_2p=b2p,
            efr_weight=float(base_kw.get("efr_weight", 1.0)),
            overbid_cap_mult=float(base_kw.get("overbid_cap_mult", 1.0)),
        )

        return {
            "should_stage": bool(ev_blind["should_bid"] or ev_0["should_bid"]),
            "bid_0_rivals": b0,
            "bid_1_rival": b1,
            "bid_2plus_rivals": b2p,
            "bid_blind": bb,
            "floor_bid_1_rival": floor_1,
            "floor_bid_2plus_rivals": floor_2p,
            "win_prob_0": float(ev_0.get("win_prob_est", 0.0)),
            "win_prob_1": float(ev_1.get("win_prob_est", 0.0)),
            "win_prob_2plus": float(ev_2p.get("win_prob_est", 0.0)),
            "win_prob_blind": float(ev_blind.get("win_prob_est", 0.0)),
            "eval_0": ev_0,
            "eval_1": ev_1,
            "eval_2plus": ev_2p,
            "eval_blind": ev_blind,
        }
