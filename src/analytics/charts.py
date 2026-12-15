"""Monthly income/expense bars (matplotlib Figure API: no global pyplot state)."""
from decimal import Decimal
from typing import Dict, List, Sequence, Tuple

from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter, MaxNLocator

INCOME_COLOR = '#007F73'
EXPENSE_COLOR = '#E58140'


def month_labels(months: Sequence[Tuple[int, int]]) -> List[str]:
    return [f'{month:02d}.{year % 100:02d}' for year, month in months]


def draw_monthly(path: str, months: Sequence[Tuple[int, int]], totals: Dict[Tuple[int, int], Tuple[Decimal, Decimal]],
                 income_label: str, expense_label: str) -> None:
    """Grouped bars for every month in `months` (missing months are drawn as zero)."""
    incomes = [float(totals.get(m, (0, 0))[0]) for m in months]
    expenses = [float(totals.get(m, (0, 0))[1]) for m in months]
    positions = range(len(months))
    width = 0.36
    figure = Figure(figsize=(min(15, max(7.2, len(months) * 0.70)), 4.9), dpi=150)
    axes = figure.subplots()
    axes.bar([p - width / 2 for p in positions], incomes, width, label=income_label, color=INCOME_COLOR)
    axes.bar([p + width / 2 for p in positions], expenses, width, label=expense_label, color=EXPENSE_COLOR)
    step = max(1, (len(months) + 11) // 12)
    axes.set_xticks(list(positions)[::step], month_labels(months)[::step], rotation=40 if len(months) > 7 else 0)
    axes.tick_params(axis='both', length=0, colors='#33465D', pad=8, labelsize=11)
    axes.spines[:].set_visible(False)
    axes.yaxis.grid(True, color='#DBE4EC', linewidth=0.9)
    axes.set_axisbelow(True)
    axes.margins(x=0.02)
    axes.set_ylim(bottom=0, top=max(incomes + expenses + [0.01]) * 1.10)
    axes.yaxis.set_major_locator(MaxNLocator(5, steps=[1, 2, 2.5, 5, 10], min_n_ticks=2))
    axes.yaxis.set_major_formatter(FuncFormatter(
        lambda v, pos: f'{v:,.4f}'.rstrip('0').rstrip('.').replace(',', ' ')))
    axes.legend(loc='lower center', bbox_to_anchor=(0.5, 1.01), ncol=2, frameon=False, fontsize=12)
    figure.tight_layout()
    figure.savefig(path)


def months_between(first: Tuple[int, int], last: Tuple[int, int]) -> List[Tuple[int, int]]:
    """Every (year, month) from first to last inclusive."""
    months = []
    year, month = first
    while (year, month) <= last:
        months.append((year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months
