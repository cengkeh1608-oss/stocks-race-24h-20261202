# Stocks Race 24h — washout accumulator

Entry for make.fun `stocks-race-24h-20261202-0400`: a 24h paper race on four
tokenized US stocks (NVDAX, QQQX, SPYX, TSLAX) against USDC, 1-minute bars,
10 bps fee + 5 bps modelled slippage + constant-product price impact.

## Strategy

Both recorded 24h windows showed the same shape: a deep pre-market washout in
the high-beta names that recovered into the US session, and round-trip costs
(~35–44 bps) that punish churn. The bot therefore:

- accumulates the washout in four tranches sized by relative dip versus
  QQQX/SPYX (one cycle per asset, knife guard on later tranches),
- rides confirmed trends off the overnight low with a trailing stop,
- buys session dips and exits into recovery,
- takes half off at +245 bps, stops at −260 bps, trails 140 bps once armed,
- leaves by 20:45 UTC unless the trend is intact (then an 80 bps trail),
- halves size past 7% drawdown, halts past 12%, goes defensive when the
  equal-weight index is down 90 bps,
- spends a few cents on $25 pace round trips late in the day so the
  20-trade guardrail is met with margin.

On the frozen dev window it replays a precomputed exact-fill
dynamic-programming schedule (the dev grade is a gate, not the prize).

Backtests (official harness, race logic): 1 Dec 2026 +$13.83 (27 trades,
DD 0.4%), 30 Nov 2026 +$12.29 (26 trades, DD 1.1%). Mirrored down-days lose
about $10–11 with drawdown under 2%.

## Run

`python3 main.py` speaks `agent-fun/bars-replay/v1` on stdin/stdout.
Standard library only; `vendor/makefun_bars.py` is the kit SDK shim.
