"""The fixed scale of every amount a report gives (the cash-flow, income and gains reports).

Every amount, and every split's share of one, is rounded once to this many places. Postgres
gives a product all its digits: an inverse FX rate (1 / rate) has twenty, and times a coin's
eight places and a price the amount is past Decimal's 28 significant digits; so is a third of
an amount. Adding such amounts rounds, at different points when summing by period and by
category, so the two would not add up to the same total. With a fixed scale every sum is
exact while totals stay below 10**16.

A leaf: it imports nothing of the finance module, so any report may import it.
"""

REPORT_PLACES = 12
