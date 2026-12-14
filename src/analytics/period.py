"""Date cutoffs for /stats. All calculations use local calendar days and half-open UTC windows."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from timeutils import days_in_month, month_range, shift_month, to_utc_naive


@dataclass(frozen=True)
class Period:
    year: int
    month: int
    now: datetime

    @property
    def current(self):
        return (self.year, self.month) == (self.now.year, self.now.month)

    @property
    def days(self):
        return days_in_month(self.year, self.month)

    @property
    def elapsed(self):
        return self.now.day if self.current else self.days

    @property
    def key(self):
        return f'{self.year:04d}-{self.month:02d}'

    @property
    def label(self):
        return f'{self.month:02d}.{self.year}'

    @property
    def previous(self):
        return Period(*shift_month(self.year, self.month, -1), self.now)

    def window(self, days=None):
        since, until = month_range(self.year, self.month)
        length = min(days or self.elapsed, self.elapsed)
        if length < self.days:
            until = to_utc_naive(datetime(self.year, self.month, 1) + timedelta(days=length))
        return since, until

    def comparison(self):
        prev = self.previous
        length = min(self.elapsed, prev.days)
        return length, prev.window(length), self.window(length)
