# Build Plan — Global AI Trading Bot (5 tasks)

This folder splits `SPEC.md` (the full super prompt v2) into five tasks you can run one at a time in Claude Code, switching models between them.

## Setup (once)
1. Create an empty project folder.
2. Copy **all** of these files into it: `SPEC.md`, `00_START_HERE.md`, and the five `TASK_*.md` files.
3. Open Claude Code in that folder.

## Order and model for each task

| # | File | What it builds | Recommended model |
|---|---|---|---|
| 1 | `TASK_1_FOUNDATION.md` | Repo, core models, config, journal DB, market rules, instrument master, data layer | **Opus 5.5** for the first session (architecture), then **Sonnet 5.5** |
| 2 | `TASK_2_RISK_ENGINE.md` | The Risk Engine, risk profiles, signed limits, seller ceilings, circuit breakers, kill switch, full risk test suite | **Opus 5.5** (whole task) |
| 3 | `TASK_3_EXECUTION_BROKERS_BACKTEST.md` | OMS, broker adapters (India, IBKR, Alpaca first, then the rest), backtester, strategy library | **Opus 5.5** for the OMS; **Sonnet 5.5** for adapters, backtester, strategies |
| 4 | `TASK_4_AI_LEARNING_INTERFACES.md` | Live preflight and wizard, AI layer, self-learning loop, dashboard, Telegram, CLI | **Opus 5.5** for the learning loop; **Sonnet 5.5** for AI plumbing and UI |
| 5 | `TASK_5_COMPLIANCE_PACKAGING_HARDENING.md` | Compliance, licensing, installer, docs, legal files, bug-matrix verification, soak test, release | **Sonnet 5.5**; **Opus 5.5** for the final release review |

Tasks must run in order: each one depends on the code from the one before.

## How to start each task
Paste this into Claude Code, changing the task file name:

```
Read SPEC.md, HANDOFF.md (if it exists) and TASK_2_RISK_ENGINE.md.
Carry out TASK_2_RISK_ENGINE.md completely. SPEC.md is the source of truth for anything the task file doesn't cover.
When finished, update HANDOFF.md as the task file describes.
```

## Switching models
- Switch with `/model` in Claude Code before pasting the start message.
- Run `/clear` between tasks. Each task begins by reading `HANDOFF.md`, so nothing is lost.
- Large tasks can span several sessions. Tell Claude "continue the task — read HANDOFF.md first" and it resumes from where it stopped.

## The handoff file
Every task ends by updating `HANDOFF.md` in the repo root with:
- What was built, and where (key files and modules)
- Public interfaces the next task depends on
- Test status (commands to run, pass counts)
- Decisions made (also recorded in `DECISIONS.md`)
- Known gaps, TODOs and risks
- The exact next step

## Ground rules that apply to every task
- LIVE is the default mode; PAPER is always available for testing (SPEC §1).
- Every order passes the Risk Engine. Nothing bypasses it.
- `Decimal` for all money, prices and quantities.
- Read each broker's current official docs before writing its adapter.
- No promised returns or win rates anywhere in code, UI, docs or marketing text.
