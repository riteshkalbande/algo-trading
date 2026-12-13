# Hypothesis — Strategy A variants for long-only crypto (BTC focus)

**Written 2026-12-13, before any backtest of these variants.** Motivation: on BTC in the 2025-12-12 → 2026-12-11
year the fast EWMAC (8/32) turned positive in mid-April and on 2026-08-21, but the slow rules (32/128, 64/256)
outvoted it and the strategy missed most of the March–April (+27 %) and August (+25 %) rallies. That year has now
been looked at, so it is **not** evidence for or against any variant below: it is reported separately as "seen".

## Variants (fixed now, not tuned afterwards)

| Id | Change to Strategy A | Thesis | Expected effect |
|---|---|---|---|
| V0 | none (baseline) | — | — |
| V1 | **Per-rule long-only floor**: each scaled rule forecast is floored at 0 before the equal-weight blend | On spot you can only be long or flat, so a bearish slow rule should not cancel a bullish fast rule; it should only fail to add | Earlier partial entries after V-shaped turns; more time in the market in bear phases (whipsaw); turnover up |
| V2 | **Faster speed set**: EWMAC 4/16, 8/32, 16/64, 32/128 (+ 12-month TSMOM); 64/256 dropped | Crypto time-series momentum is strongest at 1–4 week horizons (Liu & Tsyvinski 2021) | Faster entries and exits; higher turnover and cost drag |
| V3 | **Breakout rules added**: Carver-style continuous breakout over 20 and 40 sessions, raw = (p − mid)/(high − low) smoothed with an EWMA of span N/4 | Range breakouts react to sudden jumps within days, where moving averages take a week or more | Faster reaction to jumps like a +20 % week |
| V4 | V1 + V2 + V3 | the three effects combine | — |

All variants: forecast scalars and FDM calibrated on the training window only (as before), equal rule weights,
same vol target (15 %), same costs and the owner's limits (BTC cap 40 %, 1 % risk per position).

## Test protocol (fixed now)

* **Primary evidence:** BTC alone, 2016-12-12 → 2025-12-11 (data from 2015-12-12; first year is warm-up).
* **Out-of-design check:** the 8-coin crypto universe (the 7 non-BTC coins played no part in the motivation).
* **Robustness:** 2× costs; the three thirds of the period.
* **"Seen" year:** 2025-12-12 → 2026-12-11, reported but given little weight.
* Every variant run is a logged trial; deflated Sharpe uses the trial count.
* A variant is called an improvement only if it beats V0 on Sharpe for BTC 2016–2025 **and** on the 8-coin universe
  **and** stays positive at 2× costs. Otherwise V0 stays.

## Falsification

If V1–V4 improve the "seen" year but not 2016–2025 or the 8-coin universe, the improvement is curve-fitting to two
rallies and is rejected.

## Addendum (2026-12-13, after the event study, before any backtest of R): volume-confirmed thrust overlay

**Event study** (`research/scripts/btc_reversal_events.py`, BTC training years only). The 10 most recent mechanically
defined bottoms (lowest close within ±30 sessions, ≥ 20 % below the 90-session high, +20 % within 30 sessions) against
6 failed bottoms (same shape, < +10 %). Findings:
* Volume and volatility **at** the low do not separate real reversals from failed ones. Real bottoms were split
  between high-volatility capitulations (2020-03: realised vol 4.9× normal) and quiet ones (2021-07: 0.5×), and the
  failed bottoms had the largest volume spikes (2016-08 3.1×, 2024-08 3.5×).
* What differed came just **after** the low: day +1 averaged +8.7 % on 1.44× normal volume (failed: +3.5 %, 1.23×),
  and realised volatility stayed high (~1.75×) while the price rose.

That is close to the known "follow-through day" idea (a strong up day on above-normal volume during a rebound
attempt), so this is an adaptation, not a new discovery.

**Scan over every training day** (`research/scripts/btc_thrust_scan.py`). Signal: in a ≥ 20 % drawdown,
r_t ≥ 2σ (EWMA-32 vol known before t), volume ≥ 1.2× its 30-session median, close ≥ 5 % above the 20-session low.
* BTC 2016–2025: 45 episodes, +30-session return mean +13.1 % (median +9.7 %), up 64 % (all drawdown days: +7.8 %,
  60 %). Every (k, m) in {1.5, 2, 2.5} × {1.0, 1.2, 1.5} gave +8.7 to +14.5 %: a plateau.
* But ex-2017 the BTC mean is +4.3 % (median +5.2 %), no better than an average drawdown day.
* The 7 other coins (never examined before): the mean is above baseline for 5 of 7, but the median is negative for
  ADA, XRP and LTC, and the hit rates are 46–62 % against baselines of 46–54 %.

Expectation is therefore **weak**: a small, fat-tailed edge that may not survive costs.

**Rule R, fixed now:** when the signal fires (k = 2.0, m = 1.2), set a floor of +10 (an average long position) under
the trend forecast for the next 20 sessions; a new signal restarts the 20 sessions. R only adds long exposure; it
never cuts a trend position. Tested as V5 = V0 + R and V6 = V4 + R under the protocol above.

*Correction before any backtest:* writing the unit test showed the first scan measured the 90-session high
**including** day t, so a big up day after a steady climb could count as being "in a 20 % drawdown". The high is now
taken over the 90 sessions **before** t. The corrected scan gives 42 BTC episodes at k = 2, m = 1.2, with a +30-session
mean of +13.3 % (all drawdown days +7.6 %), and the k, m grid is still a plateau (+8.0 to +13.3 %). R is unchanged
otherwise.

## Results (2026-12-13)

`research/scripts/crypto_variants.py`: 56 backtests (7 variants × 4 windows × 2 universes), all logged. Owner limits
throughout: BTC cap 40 %, others 15 %, 1 % risk per position at a 2σ stop, 15 % vol target. Sharpe values below:

| Variant | BTC 2016–25 | BTC 2× cost | BTC walk-fwd 2021–25 | 8 coins 2016–25 | 8 coins walk-fwd | Max DD BTC / 8 | Seen year BTC |
|---|---|---|---|---|---|---|---|
| V0 baseline | 1.21 | 1.15 | 0.83 | 1.44 | 1.32 | −13 % / −17 % | −2.5 % |
| V1 rule floor | 1.23 | 1.18 | 0.92 | 1.44 | 1.29 | −11 % / −16 % | −4.2 % |
| V2 fast speeds | **1.38** | 1.30 | **1.08** | 1.59 | 1.38 | −10 % / −14 % | −1.7 % |
| V3 + breakout | **1.38** | 1.30 | 1.06 | **1.61** | 1.41 | −10 % / −14 % | −2.4 % |
| V4 = V1+V2+V3 | 1.34 | 1.26 | 0.94 | 1.60 | **1.43** | −14 % / −17 % | −3.1 % |
| V5 = V0 + R | 1.22 | 1.14 | 0.76 | 1.46 | 1.25 | −14 % / −23 % | −5.6 % |
| V6 = V4 + R | 1.29 | 1.21 | 0.83 | 1.53 | 1.33 | −17 % / −23 % | −5.5 % |

Verdict against the pre-registered rule:
* **V2 and V3 pass.** They beat V0 on BTC and on the 8 coins, at 2× costs, in all three thirds, in the walk-forward
  (scalars fitted to 2020 only) and with smaller drawdowns. They are not significant on their own: the paired t of the
  daily return difference is about 1.0–1.9, against about 2.6 needed for 6 comparisons.
* **V1 fails:** it ties V0 on the 8 coins.
* **V4 passes the letter**, but it is no better than V2 or V3 alone and has larger drawdowns.
* **Rule R (V5, V6) fails in substance.** It beats V0 by 0.01–0.02 Sharpe in-sample (noise) but is worse in the
  walk-forward, worse in the seen year, and the 8-coin drawdown goes from −17 % to −23 %. Dropped.
* **Seen year:** no variant caught the April or August 2026 rallies (best: V4/V6 at +1.2 % and +2.0 % in those
  months, while BTC rose +13 % and +25 %). **The limit is position size, not signal speed.** At a 15 % vol target on an
  asset with 60–80 % vol, and with 1 % risk per position, BTC exposure averaged 5–11 % and peaked at 23 %. The 1 %
  position-risk limit binds on 46 % of sessions; the 40 % cap binds on 11 of 3,286.

None of this changes the crypto promotion status (dropped: the 2018 crisis drawdown exceeded 10 %). V3 or V2 would
have to go through `python -m quant validate` as a new strategy version.

## Volatility sensitivity (pre-registered 2026-12-13, before running)

The owner asked whether volatility changes the result for the best variants. Two separate questions, both for V0
(reference), V2 and V3 on BTC alone, with forecast scalars and FDM fixed from the real-data calibration to 2025-12-11:

**1. Strategy vol target** (our setting). Targets 10/15/20/25/30/40 % on real BTC, 2016-12-12 → 2025-12-11 and the
seen year, in two risk settings: (a) the owner's limits as configured, and (b) a what-if where the per-position risk
limit scales with the target (1 % × target / 15 %, capped at 3 %). (b) is outside the owner's stated 0.5–1 % range
and is shown only to separate the effect of the vol target from that of the limit.
*Expectation:* Sharpe roughly flat across targets (vol targeting scales positions linearly), return and drawdown rising
with the target until the 1 % position-risk limit, the 10 % drawdown halt and the 3 % daily halt start to bind. Then
Sharpe drops, because the breakers force exits after losses.

**2. Market volatility** (simulated). Synthetic BTC histories built from the real daily log returns: each return's
deviation from the full-period mean is multiplied by k ∈ {0.5, 0.75, 1, 1.5, 2}. That keeps the drift and the start
and end price identical and changes only the noise. Open/high/low keep their ratios to the close, raised to the power
k, and volume is unchanged. For each k: the real sequence, plus 20 stationary block-bootstrap paths (mean block 30
sessions, fixed seeds) to see how much depends on the order in which history happened.
*Expectation:* exposure falls roughly as 1/k (vol targeting). Trend Sharpe falls as k rises, because the same drift
under more noise is a weaker trend, at about the rate buy-and-hold Sharpe falls. V2 and V3 beat V0 at every k if their
edge is real rather than tied to BTC's actual 2016–25 path.

### Volatility sensitivity — results (2026-12-13)

`research/scripts/btc_vol_sensitivity.py`: 60 real-data backtests (logged) and 315 synthetic ones (not logged).

**1. Vol target, owner's limits:** going from 10 % to 40 % barely changes anything. V2's average BTC exposure goes
from 8.3 % to 11.6 %, its return from +123 % to +138 %, and its Sharpe from 1.39 to 1.29, because the 1 % position-risk
limit absorbs the increase. Raising the vol target alone does not size up BTC.

**Vol target, position-risk limit scaled (what-if, outside the owner's range):** return scales and Sharpe holds up to
about 30 %, then drops.

| V2, 2016–25 | 15 % | 20 % | 25 % | 30 % | 40 % |
|---|---|---|---|---|---|
| Sharpe | 1.38 | 1.35 | 1.36 | 1.35 | 1.26 |
| Total return | +134 % | +200 % | +289 % | +386 % | +491 % |
| Max drawdown | −10 % | −13 % | −16 % | −19 % | −24 % |
| Daily 3 % halts / 10 % DD halts | 0 / 0 | 1 / 1 | 4 / 2 | 9 / 4 | 18 / 5 |
| Seen year | −1.7 % | −2.3 % | −2.9 % | −3.1 % | −4.6 % |

Above about 15–20 % the owner's 10 % drawdown halt trips repeatedly, so these targets are inconsistent with the
owner's own breakers. Bigger sizing does not rescue the seen year: it loses more, because the losing entries get bigger
too.

**2. Market volatility (synthetic, same drift and same start and end price):**
* Exposure scales as 1/k. Average BTC exposure is 25 % at half of BTC's real volatility and 4 % at double. The
  owner's limits bind far less in a calmer market.
* Trend Sharpe falls with noise (V2 bootstrap median 1.62 at k = 0.5, then 1.07, then 1.00 at k = 2) and tracks
  buy-and-hold's Sharpe (1.72 → 1.06 → 1.00). It does not beat buy-and-hold's Sharpe on reshuffled histories.
* **V2/V3's edge over V0 is a high-volatility effect.** Bootstrap paths where V2 beats V0: 7/20 at k = 0.5, 11/20 at
  0.75, 15/20 at 1, 17/20 at 1.5 and 19/20 at 2 (V3: 10, 11, 13, 16, 18). The median gain goes from −0.03 to +0.17
  Sharpe. On the real path the gain is +0.17 at k = 1, larger than the bootstrap median of +0.05, so BTC's actual
  history flatters V2/V3 somewhat.
* Caveat: the block bootstrap (mean block 30 sessions) breaks trends longer than about a month, so it understates the
  slow rules. That makes it a conservative test for V0 and a favourable one for fast rules.

Conclusion: V2/V3 are a reasonable fit for an asset as volatile as BTC (they would not help on a calm one). The size of
their edge on real data is partly luck of the path. With the owner's limits the vol target is not a useful lever.
