"""The self-learning loop (TASK 4 Part C).

The Bot improves only through **measured, gated, reversible** changes: it tunes strategy parameters and the allocation between
strategies, and nothing else.  It can never write risk limits, profiles or seller ceilings, and it can never read a signing key:
this package imports only ``bot.risk.reporting`` from the risk package (an import scan and a runtime stack guard enforce that).

* ``analytics``  nightly per strategy x market x regime statistics and measured costs
* ``regime``     explainable daily regime labels (trend strength x volatility percentile; optional HMM)
* ``allocation`` Thompson-sampling allocation that can only *reduce* position size (multiplier <= 1)
* ``optimizer``  weekly walk-forward re-optimisation with plateau scoring, Deflated Sharpe and PBO gates
* ``distill``    monthly AI distillation of lessons into *candidates* (never deployed directly)
* ``versions``   immutable strategy versions with one-click rollback
* ``promotion``  candidate -> walk-forward -> SHADOW -> customer approval -> LIVE at ramp size -> full size, plus auto-demotion
* ``loop``       the scheduled jobs that tie these together
"""
