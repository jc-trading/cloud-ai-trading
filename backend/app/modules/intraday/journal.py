"""The 1m engine's per-session journal (P5c D-9R) — plain files, no DB.

``{root}/{session}/`` holds everything a replay needs: ``context.json`` and
``prior.parquet`` frozen when the session starts, then ``bars.parquet`` (the
bar of each union symbol stamped exactly at that minute) and ``minutes.parquet``
(mode, per-group gating, stream beat). Each minute rewrites bars first, then
minutes, both via a temp file and ``os.replace``; a minute counts as recorded
only once it is in ``minutes.parquet``, so a crash between the two writes
leaves it unrecorded and the rewrite replaces its bars. Every write is fsynced
(file, then directory) before the groups commit, so a host crash cannot keep a
committed ledger row whose minute the journal lost.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import date
from pathlib import Path

import pandas as pd

_BAR_FIELDS = ("open", "high", "low", "close", "volume")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _utc(t) -> pd.Timestamp:
    t = pd.Timestamp(t)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _ts_col(values) -> pd.Series:
    return pd.to_datetime(pd.Series(values, dtype="object"), utc=True).astype("datetime64[ns, UTC]")


def _day_dirs(root: Path) -> list[str]:
    if not root.is_dir():
        return []
    out = []
    for p in root.iterdir():
        if p.is_dir() and _DAY.match(p.name):
            try:
                date.fromisoformat(p.name)
            except ValueError:
                continue
            out.append(p.name)
    return sorted(out)


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_atomic(path: Path, df: pd.DataFrame) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "wb") as f:
            df.to_parquet(f, index=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


def _write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


class Journal:
    def __init__(self, root: Path, session: date):
        self.root = Path(root)
        self.session = session
        self.dir = self.root / session.isoformat()

    @property
    def _context_path(self) -> Path:
        return self.dir / "context.json"

    @property
    def _prior_path(self) -> Path:
        return self.dir / "prior.parquet"

    @property
    def _bars_path(self) -> Path:
        return self.dir / "bars.parquet"

    @property
    def _minutes_path(self) -> Path:
        return self.dir / "minutes.parquet"

    def has_context(self) -> bool:
        return self._context_path.exists()

    def write_context(self, context: dict, prior: dict[str, pd.DataFrame]) -> None:
        if self._context_path.exists():
            raise FileExistsError(str(self._context_path))
        self.dir.mkdir(parents=True, exist_ok=True)
        frames = []
        for sym in sorted(prior):
            df = prior[sym]
            frames.append(pd.DataFrame({
                "symbol": pd.Series([sym] * len(df), dtype="object"),
                "ts": _ts_col(list(df["ts"])),
                **{c: df[c].astype("float64").to_numpy() for c in _BAR_FIELDS}}))
        out = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame({
            "symbol": pd.Series([], dtype="object"), "ts": _ts_col([]),
            **{c: pd.Series([], dtype="float64") for c in _BAR_FIELDS}})
        _write_atomic(self._prior_path, out)
        _write_text_atomic(self._context_path, json.dumps(context, sort_keys=True))

    def read_context(self) -> dict:
        return json.loads(self._context_path.read_text())

    def read_prior(self) -> dict[str, pd.DataFrame]:
        df = pd.read_parquet(self._prior_path)
        out: dict[str, pd.DataFrame] = {}
        for sym, part in df.groupby("symbol", sort=True):
            frame = part.drop(columns=["symbol"]).reset_index(drop=True)
            frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
            out[str(sym)] = frame.loc[:, ["ts", *_BAR_FIELDS]]
        return out

    def _minutes_df(self) -> pd.DataFrame | None:
        if not self._minutes_path.exists():
            return None
        return pd.read_parquet(self._minutes_path)

    def minutes(self) -> list[pd.Timestamp]:
        df = self._minutes_df()
        if df is None:
            return []
        return [_utc(t) for t in df["minute_ts"]]

    def has_minute(self, t) -> bool:
        return _utc(t) in set(self.minutes())

    def append_minute(self, t, bars: dict[str, dict], providers: dict[str, str | None],
                      gating: dict[str, str], mode: str, stream_beat_at, processed_at) -> None:
        t = _utc(t)
        recorded = self.minutes()
        if recorded and t <= recorded[-1]:
            raise ValueError(f"minute {t} is not after {recorded[-1]}")
        self.dir.mkdir(parents=True, exist_ok=True)
        syms = sorted(bars)
        new_bars = pd.DataFrame({
            "minute_ts": _ts_col([t] * len(syms)),
            "symbol": pd.Series(syms, dtype="object"),
            **{c: pd.Series([float(bars[s][c]) for s in syms], dtype="float64")
               for c in _BAR_FIELDS},
            "provider": pd.Series([providers.get(s) for s in syms], dtype="object")})
        if self._bars_path.exists():
            old = pd.read_parquet(self._bars_path)
            old = old[pd.to_datetime(old["minute_ts"], utc=True) != t]
            new_bars = pd.concat([old, new_bars], ignore_index=True) if len(old) else new_bars
        _write_atomic(self._bars_path, new_bars)

        row = pd.DataFrame({
            "minute_ts": _ts_col([t]),
            "mode": pd.Series([mode], dtype="object"),
            "gating": pd.Series([json.dumps(gating, sort_keys=True)], dtype="object"),
            "stream_beat_at": _ts_col([None if stream_beat_at is None
                                       else _utc(stream_beat_at)]),
            "processed_at": _ts_col([_utc(processed_at)])})
        old = self._minutes_df()
        minutes = pd.concat([old, row], ignore_index=True) if old is not None else row
        _write_atomic(self._minutes_path, minutes)

    def read_minute(self, t) -> tuple[dict[str, dict], dict[str, str | None], dict[str, str], str]:
        t = _utc(t)
        df = self._minutes_df()
        if df is None:
            raise KeyError(t)
        hit = df[pd.to_datetime(df["minute_ts"], utc=True) == t]
        if hit.empty:
            raise KeyError(t)
        gating = json.loads(hit["gating"].iloc[0])
        mode = str(hit["mode"].iloc[0])
        bars: dict[str, dict] = {}
        providers: dict[str, str | None] = {}
        if self._bars_path.exists():
            b = pd.read_parquet(self._bars_path)
            b = b[pd.to_datetime(b["minute_ts"], utc=True) == t]
            for rec in b.to_dict("records"):
                sym = str(rec["symbol"])
                bars[sym] = {c: float(rec[c]) for c in _BAR_FIELDS}
                prov = rec["provider"]
                providers[sym] = None if prov is None or pd.isna(prov) else str(prov)
        return bars, providers, gating, mode

    def is_complete(self, last_minute) -> bool:
        recorded = self.minutes()
        return bool(recorded) and recorded[-1] == _utc(last_minute)

    @staticmethod
    def latest_session(root: Path) -> date | None:
        days = _day_dirs(Path(root))
        return date.fromisoformat(days[-1]) if days else None

    @staticmethod
    def prune(root: Path, keep: int) -> list[str]:
        root = Path(root)
        days = _day_dirs(root)
        doomed = days[:-keep] if keep > 0 else days
        for name in doomed:
            shutil.rmtree(root / name)
        return doomed
