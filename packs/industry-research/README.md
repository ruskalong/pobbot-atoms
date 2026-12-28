# `industry-research` — Adversarial Industry Research Pack (Zero-Code Friendly)

Designed for **industry researchers, analysts, and strategy leads** — zero programming or Git knowledge required.

## Why Orthogonal Checks & Balances Matter in Research

A single AI prompt naturally suffers from **confirmation bias**: if you ask it to research a promising industry, it cherry-picks bullish data and smooths over margin risks.

This pack splits research into **4 strictly separated specialist atoms** so no single voice can fool you:

| Atom | Mode | Single Responsibility |
| --- | --- | --- |
| `find-industry` | Read-Only | Collects verifiable primary-source facts (filings, earnings calls, supply-chain data) with citations — **zero investment opinion** |
| `data-model` | Read-Only | Builds bottom-up TAM/SAM/SOM, unit economics, peer matrices & sensitivity tables — **explicit formulas, zero narrative fluff** |
| `review-bear` | Read-Only (Veto) | Attacks the consensus thesis, checks cherry-picked bases, cyclicality traps & hidden margin risks — **holds veto power before publication** |
| `note-research` | Writer | Synthesizes verified facts + quant models + bear-case rebuttals into a crisp executive memo — **zero uncited numbers** |

```text
find-industry (Facts) + data-model (Math)  ──►  review-bear (Adversarial Veto Gate)  ──►  note-research (Final Memo)
```

## Coordinator Inline Handoff Contract

1. The 3 strictly read-only atoms (`find-industry`, `data-model`, `review-bear`) return structured Markdown tables and verdicts inline to the coordinator (which may optionally archive them in the user's local private research folder).
2. The coordinator MUST pass `find-industry`'s fact ledger and `data-model`'s tables to `review-bear` first; `review-bear` MUST issue `PASS` or `CONDITIONAL PASS` before invoking `note-research`.
3. Only `note-research` writes the final executive memo inside the user's local private research folder, preserving every citation and addressing every P0 bear-case risk.

## Privacy Guarantee (Methodology Open, Your Research Private Forever)

- Only the **4 agent role definitions** live in this public pack.
- All your **company names, client briefs, financial spreadsheets, and finished reports** stay 100% on your own computer in your private local folder — NEVER uploaded.
- Add client/employer/deal names to `~/.pob-atoms/deny-terms.txt` so `pob-atoms` mechanically blocks accidental leaks.

## Zero-Code Quick Start (Just Paste to Your AI)

Paste this into Antigravity, Claude Code, Codex, or Cursor:

> "Read `https://github.com/ruskalong/pobbot-atoms` (or in China: `https://pobbot.com/atoms/llms.txt`), install the `industry-research` pack for me, set up a private local workspace for my confidential files, and guide me to add my company/client names to `~/.pob-atoms/deny-terms.txt`."
