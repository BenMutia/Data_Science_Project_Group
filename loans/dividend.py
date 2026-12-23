"""Financial-year interest and the members' dividend.

The year is whatever date range staff set (it is not a calendar year).  Interest EARNED = interest on loans whose
final payment date falls from `fy_start` up to `fy_end` (or today when no end is set).  Projected interest still
looks at loans borrowed in the year.
Dividend pool = dividend_percent % of that interest, shared equally between members ticked "Shares in the dividend".
"""
from decimal import ROUND_HALF_UP, Decimal

from . import calc
from .models import Client, Loan, LoanSettings

ZERO = Decimal("0")


def in_year(row, site):
    d = row.date_borrowed
    return (site.fy_start is None or d >= site.fy_start) and (site.fy_end is None or d <= site.fy_end)


def paid_in_year(row, site):
    d = row.final_date
    return d is not None and (site.fy_start is None or d >= site.fy_start) and (site.fy_end is None or d <= site.fy_end)


def year_figures(rows=None, site=None):
    site = site or LoanSettings.load()
    rows = rows if rows is not None else [l.row for l in Loan.objects.select_related("client")]
    fy = [r for r in rows if in_year(r, site)]
    earned = sum((r.interest or ZERO for r in rows if r.status == calc.PAID and paid_in_year(r, site)), ZERO)
    projected = sum((r.payment_expected - r.amount for r in fy), ZERO)
    sharers = Client.objects.filter(is_member=True, gets_dividend=True).count()
    pool = (earned * site.dividend_percent / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
    each = (pool / sharers).quantize(Decimal("0.01"), ROUND_HALF_UP) if sharers else ZERO
    proj_pool = (projected * site.dividend_percent / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return {"name": site.fy_name, "start": site.fy_start, "end": site.fy_end, "loans": len(fy),
            "earned": earned, "projected": projected, "percent": site.dividend_percent,
            "pool": pool, "sharers": sharers, "each": each,
            "projected_each": (proj_pool / sharers).quantize(Decimal("0.01"), ROUND_HALF_UP) if sharers else ZERO,
            "published": site.dividend_published}


def share_table(site=None):
    """Per member who shares the dividend: earned (working figure), disbursed (recorded payouts this year), balance."""
    from .models import DividendPayout
    site = site or LoanSettings.load()
    fig = year_figures(site=site)
    paid = {}
    for pay in DividendPayout.objects.filter(fy_name=site.fy_name):
        paid[pay.client_id] = paid.get(pay.client_id, ZERO) + pay.amount
    rows = []
    for c in Client.objects.filter(is_member=True, gets_dividend=True).order_by("name"):
        got = paid.get(c.pk, ZERO)
        last = DividendPayout.objects.filter(client=c, fy_name=site.fy_name).order_by("-paid_on", "-id").first()
        rows.append({"client": c, "earned": fig["each"], "disbursed": got,
                     "balance": max(fig["each"] - got, ZERO), "last_paid": last.paid_on if last else None})
    return fig, rows


def member_payout(client, site=None):
    """(total disbursed this year, date of the latest payout) - None when nothing has been sent to this member."""
    from .models import DividendPayout
    site = site or LoanSettings.load()
    pays = list(DividendPayout.objects.filter(client=client, fy_name=site.fy_name).order_by("-paid_on", "-id"))
    if not pays:
        return None
    return {"amount": sum((p.amount for p in pays), ZERO), "paid_on": pays[0].paid_on}
