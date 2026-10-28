"""1m parity (P5c D-9R) — ``python -m app.modules.intraday.parity``.

For each group frozen in a session's journal, three comparisons against the
engine's ``intraday_events``:

  journal   replay the journaled minutes through ``step`` up to the cursor the
            engine's ``intraday`` runs row recorded; every event must match
  sip       the same minutes over the store's SIP day files (once every
            shortlisted file is SIP): fills paired by side, symbol, reason, minute
  backtest  ``run_sessions`` over the same shortlist; same fill set or not

It reads the journal and the event rows only, never ``intraday_group_state``,
which the next session resets. Without ``--write`` nothing is written.

    python -m app.modules.intraday.parity --date D --journal-root P --out-root P \\
        [--bars-root P] [--write]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import statistics
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from uuid import UUID

import pandas as pd
from sqlalchemy import select

from quant import config as qconfig
from quant.backtest.intraday import DayContext, Event, GroupDayState, step
from quant.backtest.intraday_costs import IntradayCostModel
from quant.data import intraday_data, store
from quant.engine.intraday_strategies import orb_score
from quant.engine.screener import parse_spec
from quant.engine.strategies import get_spec
from quant.engine.trade_rules import IntradayTradeSettings, parse_trade_settings
from quant.research import intraday_backtest
from quant.research.intraday_backtest import COST_MODEL_LABEL, IntradayGroupConfig

from app.modules.intraday.journal import Journal
from app.modules.intraday.models import IntradayEvent
from app.modules.strategy_groups.models import StrategyGroup, StrategyGroupRun

logger = logging.getLogger(__name__)

_BAR_FIELDS = ("open", "high", "low", "close", "volume")


def _utc(t) -> pd.Timestamp:
    t = pd.Timestamp(t)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _sip_bars(symbol: str, session: date) -> dict[pd.Timestamp, dict]:
    df = intraday_data.day_bars(symbol, session)
    return {_utc(ts): {c: float(v) for c, v in zip(_BAR_FIELDS, vals)}
            for ts, *vals in zip(df["ts"], df["open"], df["high"], df["low"], df["close"],
                                 df["volume"])}


def replay_group(journal: Journal, gid, *, until, bars_source="journal") -> list[Event]:
    """The group's events from its journaled minutes up to ``until``, with the
    engine's exact step arguments; ``bars_source="sip"`` swaps in the store's
    current day files for the same minutes and union."""
    return _replay(journal, gid, until=until, bars_source=bars_source)[0]


def _replay(journal: Journal, gid, *, until, bars_source) -> tuple[list[Event], GroupDayState]:
    context = journal.read_context()
    g = context["groups"][str(gid)]
    session = date.fromisoformat(context["session"])
    rth = (_utc(context["rth"][0]), _utc(context["rth"][1]))
    cfg = None if g["refused"] is not None else get_spec(g["strategy_key"]).build(g["params"])
    trade = parse_trade_settings(g["trade_json"], timeframe="1m") or IntradayTradeSettings()
    ctx = DayContext.from_prior(journal.read_prior())
    dsc = g["day_start_cash"]
    state = GroupDayState(session, dsc, {}, [], {}, dsc)
    shortlist = g["shortlist"]
    costs = IntradayCostModel()
    sip = {s: _sip_bars(s, session) for s in context["union"]} if bars_source == "sip" else None
    events: list[Event] = []
    if until is None:
        return events, state
    until = _utc(until)
    for m in journal.minutes():
        if m > until:
            break
        bars, _, gating, mode = journal.read_minute(m)
        if sip is not None:
            bars = {s: sip[s][m] for s in context["union"] if m in sip[s]}
        ctx.add_minute(m, bars)
        gate = gating.get(str(gid), "ok")
        if gate.startswith("fail_closed"):
            break
        events += step(state, ctx, m, strategy=orb_score if cfg is not None else None,
                       strategy_cfg=cfg, trade=trade, costs=costs, adv=context["adv"],
                       gating=gate, score_floor=g["score_floor"], watched=shortlist,
                       shortlist=shortlist, rth=rth, risk_pct=context["risk_pct"], mode=mode)
    return events, state


def _key(kind, side, symbol, reason, minute_ts, ref) -> tuple:
    return (kind, side, symbol, reason, _utc(minute_ts), ref)


def compare_journal(replayed: list[Event], rows: list[IntradayEvent]) -> dict:
    """Event-by-event match on (kind, side, symbol, reason, minute, ref); a fill
    must also agree on raw price (1e-6) and quantity (relative 1e-6)."""
    rep = Counter(_key(e.kind, e.side, e.symbol, e.reason, e.bar_ts, e.ref) for e in replayed)
    live = Counter(_key(r.kind, r.side, r.symbol, r.reason, r.minute_ts, r.ref) for r in rows)
    only_replay = sum((rep - live).values())
    only_live = sum((live - rep).values())
    rep_fills = {_key(e.kind, e.side, e.symbol, e.reason, e.bar_ts, e.ref): e
                 for e in replayed if e.kind == "fill"}
    differ = 0
    for r in rows:
        if r.kind != "fill":
            continue
        e = rep_fills.get(_key(r.kind, r.side, r.symbol, r.reason, r.minute_ts, r.ref))
        if e is None:
            continue
        if abs(float(r.raw_price) - e.raw_price) > 1e-6 or \
                abs(float(r.qty) - e.qty) > 1e-6 * max(abs(e.qty), 1e-12):
            differ += 1
    mismatches = only_replay + only_live + differ
    return {"journal_match": mismatches == 0, "mismatches": mismatches,
            "only_replay": only_replay, "only_live": only_live}


def _sip_section(journal: Journal, gid, until, rows, shortlist, session) -> dict:
    paths = [store.bar_path(s, intraday_data.TIMEFRAME, session.isoformat()) for s in shortlist]
    if any(store.parquet_provider(p) != qconfig.PROVIDER_HISTORICAL for p in paths if p.exists()):
        return {"status": "pending", "fills": None, "pnl": None, "matched": None,
                "only_live": None, "only_sip": None, "price_diff_bps_median": None}
    sip_events, sip_state = _replay(journal, gid, until=until, bars_source="sip")
    sip_fills = [e for e in sip_events if e.kind == "fill"]
    live_fills = [r for r in rows if r.kind == "fill"]
    live_by = {(r.side, r.symbol, r.reason, _utc(r.minute_ts)): r for r in live_fills}
    sip_by = {(e.side, e.symbol, e.reason, _utc(e.bar_ts)): e for e in sip_fills}
    matched = [k for k in live_by if k in sip_by]
    diffs = [abs(sip_by[k].raw_price - float(live_by[k].raw_price))
             / float(live_by[k].raw_price) * 1e4 for k in matched]
    return {"status": "ok", "fills": len(sip_fills),
            "pnl": round(sip_state.cash - sip_state.day_start_equity, 2),
            "matched": len(matched), "only_live": len(live_by) - len(matched),
            "only_sip": len(sip_by) - len(matched),
            "price_diff_bps_median": round(statistics.median(diffs), 4) if diffs else 0.0}


def _fill_set(items) -> set:
    return {(side, symbol, reason, _utc(ts), round(float(raw), 6), round(float(qty), 6))
            for side, symbol, reason, ts, raw, qty in items}


async def run_parity(db, session, *, journal_root, now, final: bool,
                     bars_root=None) -> dict[str, dict]:
    """Parity of every group frozen in ``session``'s journal, keyed by group id."""
    saved = qconfig.BARS_ROOT
    if bars_root is not None:
        qconfig.BARS_ROOT = Path(bars_root)
    try:
        return await _run_parity(db, session, journal_root=journal_root, final=final)
    finally:
        qconfig.BARS_ROOT = saved


async def _run_parity(db, session, *, journal_root, final) -> dict[str, dict]:
    journal = Journal(Path(journal_root), session)
    context = journal.read_context()
    results: dict[str, dict] = {}
    for gid, g in context["groups"].items():
        group_id = UUID(gid)
        run = (await db.execute(
            select(StrategyGroupRun).where(StrategyGroupRun.group_id == group_id,
                                           StrategyGroupRun.cycle == "intraday",
                                           StrategyGroupRun.session_date == session)
            .order_by(StrategyGroupRun.created_at.desc()).limit(1))).scalar_one_or_none()
        base = {"session": session.isoformat(), "cost_model": COST_MODEL_LABEL}
        if run is None:
            results[gid] = {**base, "status": "engine_unfinished", "journal_match": None,
                            "mismatches": None, "only_replay": None, "only_live_events": None,
                            "live": None, "sip": None, "backtest": None, "feeds": {},
                            "cursor": None, "ready": False}
            continue
        meta = run.meta or {}
        cursor = meta.get("cursor")
        until = _utc(cursor) if cursor else None
        rows = list((await db.execute(
            select(IntradayEvent).where(IntradayEvent.group_id == group_id,
                                        IntradayEvent.session_date == session)
            .order_by(IntradayEvent.minute_ts, IntradayEvent.seq))).scalars().all())
        cmp = compare_journal(replay_group(journal, gid, until=until), rows)
        live_fills = [r for r in rows if r.kind == "fill"]
        sip = _sip_section(journal, gid, until, rows, g["shortlist"], session)
        backtest = {"fills": None, "pnl": None, "match": None}
        if sip["status"] == "ok" and g["refused"] is None:
            screener = (await db.execute(select(StrategyGroup.screener_json).where(
                StrategyGroup.id == group_id))).scalar_one_or_none()
            trade = parse_trade_settings(g["trade_json"], timeframe="1m") \
                or IntradayTradeSettings()
            gc = IntradayGroupConfig(g["strategy_key"],
                                     get_spec(g["strategy_key"]).build(g["params"]),
                                     parse_spec(screener or {}), g["day_start_cash"],
                                     {"per_trade_risk_pct": context["risk_pct"]}, trade,
                                     g["score_floor"])
            res = intraday_backtest.run_sessions(
                gc, [session], {session: [(s, 0.0) for s in g["shortlist"]]})
            bt_fills = [e for e in res.events if e.kind == "fill"]
            backtest = {
                "fills": len(bt_fills),
                "pnl": round(float(res.equity.iloc[-1]) - g["day_start_cash"], 2),
                "match": _fill_set((e.side, e.symbol, e.reason, e.bar_ts, e.raw_price, e.qty)
                                   for e in bt_fills)
                == _fill_set((r.side, r.symbol, r.reason, r.minute_ts, r.raw_price, r.qty)
                             for r in live_fills)}
        status = "ok" if cmp["journal_match"] else "mismatch"
        results[gid] = {
            **base, "status": status, "journal_match": cmp["journal_match"],
            "mismatches": cmp["mismatches"], "only_replay": cmp["only_replay"],
            "only_live_events": cmp["only_live"],
            "live": {"fills": len(live_fills), "pnl": meta.get("pnl")},
            "sip": sip, "backtest": backtest,
            "feeds": dict(Counter(r.feed for r in live_fills if r.feed is not None)),
            "cursor": cursor, "ready": sip["status"] == "ok" or bool(final)}
    return results


async def write_parity(db, session, results, *, out_root, notify) -> None:
    out_dir = Path(out_root) / session.isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    bad = []
    for gid, r in results.items():
        if r["journal_match"]:
            outcome = "ok"
        elif r["status"] == "engine_unfinished":
            outcome = "skipped"
        else:
            outcome = "error"
            bad.append(gid)
        db.add(StrategyGroupRun(group_id=UUID(gid), cycle="intraday_parity",
                                session_date=session, seq=0, outcome=outcome, meta=r))
        (out_dir / f"{gid}.json").write_text(json.dumps(r, sort_keys=True))
    await db.flush()
    if bad:
        await notify("data_warning", "critical", {
            "text": f"⚠️ 1m parity {session}: journal replay != engine events for "
                    f"{len(bad)} group(s): {', '.join(bad)}"})


async def _amain(args) -> int:
    from app.celery_database import CeleryAsyncSessionLocal
    from app.modules.notifications.service import notify

    if args.bars_root:
        qconfig.BARS_ROOT = Path(args.bars_root)
    async with CeleryAsyncSessionLocal() as db:
        try:
            results = await run_parity(db, args.date, journal_root=args.journal_root,
                                       now=pd.Timestamp.now(tz="UTC"), final=False)
            print(f"PARITY {json.dumps(results, sort_keys=True)}", flush=True)
            if args.write:
                await write_parity(db, args.date, results, out_root=args.out_root,
                                   notify=notify)
                await db.commit()
            else:
                await db.rollback()
        except BaseException:
            await db.rollback()
            raise
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="1m parity: journal / SIP / backtest vs engine")
    ap.add_argument("--date", required=True, type=date.fromisoformat)
    ap.add_argument("--journal-root", required=True)
    ap.add_argument("--out-root", required=True)
    ap.add_argument("--bars-root", default=None)
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    import app.models_registry  # noqa: F401

    try:
        return asyncio.run(_amain(args))
    except Exception:
        logger.exception("parity failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
