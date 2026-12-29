"""The reader of Binance's public daily files, on made-up files only."""

import io
import zipfile
from datetime import UTC, date, datetime

import pytest

from app.research import binance_daily as bd


def _file(directory, month, days, *, scale=1_000, header=False, high=12.0):
    lines = ["open_time,open,high,low,close"] if header else []
    for day in days:
        stamp = int(datetime(*map(int, month.split("-")), day, tzinfo=UTC).timestamp()) * scale
        lines.append(f"{stamp},10,{high},9,11,1,0,0,0,0,0,0")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(f"X-1d-{month}.csv", "\n".join(lines))
    (directory / f"X-1d-{month}.zip").write_bytes(out.getvalue())


def test_milliseconds_microseconds_and_a_header_give_one_unbroken_run(tmp_path):
    _file(tmp_path, "2024-12", range(30, 32))
    _file(tmp_path, "2025-01", range(1, 32), scale=1_000_000, header=True)
    table = bd.load("X", "2024-12", "2025-01", tmp_path)
    assert (len(table), table.index[0], table.index[-1]) == (33, date(2024, 12, 30), date(2025, 1, 31))
    assert list(table.iloc[0]) == [10.0, 12.0, 9.0, 11.0]


@pytest.mark.parametrize("days", [[1, 2, 4], [1, 2, 2, 3], [2, 1, 3], list(range(1, 28))])
def test_a_gap_a_repeat_a_wrong_order_or_a_short_end_is_refused(tmp_path, days):
    _file(tmp_path, "2025-02", days)
    with pytest.raises(ValueError, match="missing"):
        bd.load("X", "2025-02", "2025-02", tmp_path)


def test_a_close_outside_the_days_range_is_refused(tmp_path):
    _file(tmp_path, "2025-02", range(1, 29), high=10.5)
    with pytest.raises(ValueError, match="range"):
        bd.load("X", "2025-02", "2025-02", tmp_path)


def test_a_bar_that_does_not_open_at_midnight_is_refused():
    with pytest.raises(ValueError, match="midnight"):
        bd.opening_day(int(datetime(2025, 2, 1, 1, tzinfo=UTC).timestamp()) * 1_000)


def test_a_file_that_fails_its_checksum_is_not_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(bd, "_read", lambda url: b"0" * 64 + b"  x.zip" if url.endswith("CHECKSUM") else b"body")
    with pytest.raises(ValueError, match="checksum"):
        bd.download("X", "2025-02", "2025-02", tmp_path)
    assert not list(tmp_path.iterdir())
