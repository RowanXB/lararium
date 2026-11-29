"""Average cost per holding, and every sale with its realised gain (investment returns design
§4.5). Pure: it replays the transactions holding_events loads and touches no database.

Each security holding on a `holding` side (an account in reports not in snapshots mode, or In
transit) has a pool: its quantity, the part of it of unknown cost, and the cost of the rest in
the report currency, each event valued on its day. Money has no pool, nor has an account in
snapshots mode or one left out of reports. The transactions are replayed in booking order
(day, occurred time, id); a corporate action merged over several days is one step there.

The events are the design's table, row by row:

- a buy (a leg with a unit, arriving) adds its quantity at its value plus its trade-fee share;
  a sell (a leg with a unit, departing) is a sale: its value less its fee share, less the
  average cost of the quantity sold;
- a coin given up in a trade without a unit of its own (a swap's departing leg, a coin paid
  as a trade fee) is a sale at the value leg_values gives it; one taken in a swap without a
  unit is bought at that value;
- a transfer in kind (the same security departing one pool and arriving at another, in one
  transaction: In transit stands between the two days of a paired transfer) moves the
  departing average cost with the quantity, and its unknown quantity in proportion;
- a reward (an income-kind transaction) adds its quantity at its income value;
- a corporate action on one instrument (a split) changes the quantity, not the cost, but one
  that empties a pool lets its cost leave and shares put into an empty pool are of unknown
  cost (a Trading 212 acquisition's fills are separate transactions); across instruments,
  what departs gives its cost to the arriving securities in proportion to their value, and
  the share that arrives as money is a sale of what departed;
- an opening balance or another arrival in kind adds quantity of unknown cost; a departure in
  kind or a coin spent on a non-trade fee takes average cost and realises nothing;
- a sale past zero opens a short at its proceeds per unit (net of its fee share), a buy back
  towards zero realises against that average, and one past zero opens a long for the rest.

A value leg_values cannot give (no price or rate) leaves that quantity's cost unknown. A
departure takes the known and unknown quantity in proportion, and a sale's realised figure is
its known share's. Amounts are rounded once each to the reports' scale (report_scale), half
away from zero, as gains rounds them.

A hybrid account's snapshot drift (a drift leg, holding_events) is replayed in booking order
as an arrival or a departure in kind: what it adds is of unknown cost, what it removes takes
average cost from the known and unknown parts in proportion, with no sale. A snapshot that
counted a posting booked on a later day (it absorbed it) has a leg on that day taking the
count back, and each leg is replayed on its own day, so a sale between the two sees what the
snapshot showed. The postings it counted occurred by the snapshot's moment, one at that very
moment included, so on their booking day, as on the snapshot's own day, they come before the
snapshot's step and the rest of the day after it. A snapshot's split of its own day's drift
into what it counted early and the rest does not depend on the range's end: a leg booked
after it is not replayed but still splits the drift. A buy counted early arrives of unknown
cost on the snapshot's day; on the buy's day, at the snapshot's moment (right after the
buy), that quantity leaves, its unknown part first, so the bought shares keep the buy's
cost. A sale counted early departs at average cost on the snapshot's day; on the sale's day,
before its postings, that piece comes back for the sale to take. Arrivals are replayed
before departures on the snapshot's day.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import UUID

from lararium.modules.finance.gains import fee_shares, leg_values, swap_legs, trade_fees
from lararium.modules.finance.holding_events import HoldingKey, Leg, Txn
from lararium.modules.finance.report_scale import REPORT_PLACES

_UNIT = Decimal(1).scaleb(-REPORT_PLACES)
# A share of a quantity is rounded to the finest unit any source posts (an ether's wei).
_QUANTUM = Decimal(1).scaleb(-18)
_PRECISION = 100
_ZERO = Decimal(0)
# A step's place on its day: before the day's transactions, or among them in booking order.
_BEFORE, _AMONG = 0, 1
# At one moment, a transaction comes before a snapshot's step: the snapshot counted it.
_POSTED, _SNAPSHOT = 0, 1

type _Step = tuple[tuple[date, int, datetime, int, UUID, int], Callable[[], None]]


@dataclass(frozen=True)
class Pool:
    quantity: Decimal  # known + unknown; negative for a short
    unknown_quantity: Decimal
    cost: Decimal  # of the known quantity, in the report currency


@dataclass(frozen=True)
class Sale:
    transaction_id: UUID
    booking_date: date
    key: HoldingKey
    quantity: Decimal  # positive
    proceeds: Decimal | None
    cost: Decimal | None  # of the known share
    realised: Decimal | None  # None when proceeds (or a fee) are missing
    fees: Decimal
    unknown_share: Decimal  # 0..1, the part sold from unknown-cost quantity


@dataclass
class _Pool:
    quantity: Decimal = _ZERO
    unknown: Decimal = _ZERO
    cost: Decimal = _ZERO


@dataclass(frozen=True)
class _Piece:  # a quantity with its unknown part and its known part's cost
    quantity: Decimal
    unknown: Decimal
    cost: Decimal

    def scaled(self, quantity: Decimal) -> "_Piece":
        """The part of the piece of this quantity, in proportion."""
        if quantity == self.quantity:
            return self
        return _Piece(
            quantity,
            _proportion(self.unknown, quantity, self.quantity),
            _round(self.cost * quantity / self.quantity),
        )

    def minus(self, other: "_Piece") -> "_Piece":
        return _Piece(
            self.quantity - other.quantity, self.unknown - other.unknown, self.cost - other.cost
        )

    @property
    def known_share(self) -> Decimal:
        return (self.quantity - self.unknown) / self.quantity


@dataclass(frozen=True)
class _Cover:  # a buy, which realises what it takes back of a short
    txn: Txn
    day: date
    value: Decimal | None
    fee: Decimal | None


def _round(amount: Decimal) -> Decimal:
    return amount.quantize(_UNIT, rounding=ROUND_HALF_UP)


def _proportion(part: Decimal, quantity: Decimal, whole: Decimal) -> Decimal:
    """`part` of `whole`, scaled to `quantity`; exact when the part is none or all."""
    if part == 0:
        return _ZERO
    if part == whole:
        return quantity
    return (part * quantity / whole).quantize(_QUANTUM, rounding=ROUND_HALF_UP)


def _known(value: Decimal | None, fee: Decimal | None) -> Decimal | None:
    return None if value is None or fee is None else value + fee


def _key(leg: Leg) -> HoldingKey:
    return HoldingKey(leg.account_id, leg.instrument_id)


def _pooled(leg: Leg) -> bool:
    return leg.side == "holding" and not leg.fiat


def replay(
    txns: Iterable[Txn], report_currency_id: UUID, end: date | None = None
) -> tuple[dict[HoldingKey, Pool], list[Sale]]:
    """Every pool after the transactions, and every sale, in booking order, as they stand at
    the end of `end` (default: after every step). The transactions are those that move a
    holding, voids left out (holding_events loads them so). A snapshot's legs booked after
    `end` still split its own day's drift, so a figure by `end` is the same whatever `end` is."""
    with localcontext(prec=_PRECISION):
        replayer = _Replay(report_currency_id)
        steps: list[_Step] = []
        for txn in txns:
            if txn.legs and all(leg.drift for leg in txn.legs):
                steps += replayer.drift_steps(txn)
            else:
                steps.append(
                    (
                        (txn.day, _AMONG, txn.occurred_at, _POSTED, txn.id, 0),
                        lambda txn=txn: replayer.run(txn),
                    )
                )
        for (day, *_), step in sorted(steps, key=lambda s: s[0]):
            if end is None or day <= end:
                step()
        pools = {
            key: Pool(pool.quantity, pool.unknown, pool.cost)
            for key, pool in replayer.pools.items()
        }
        return pools, replayer.sales


class _Replay:
    def __init__(self, report_currency_id: UUID) -> None:
        self.report = report_currency_id
        self.pools: defaultdict[HoldingKey, _Pool] = defaultdict(_Pool)
        self.sales: list[Sale] = []
        # What a snapshot's day took of a sale it counted early, by (snapshot, leg position).
        self.counted: dict[tuple[UUID, int], _Piece] = {}

    def run(self, txn: Txn) -> None:
        values = leg_values(txn, self.report)
        if txn.corporate_action is not None:
            swap = swap_legs(txn)
            if swap is None:
                self._split(txn)
            else:
                self._action(txn, swap, values)
            for leg in txn.legs:  # a coin spent on a fee in the event
                if _pooled(leg) and leg.is_fee:
                    self.in_kind(_key(leg), leg.quantity)
            return

        fees = trade_fees(txn)
        fee_positions = {leg.position for leg in fees}
        fee_known = all(values[leg.position] is not None for leg in fees)
        shares = fee_shares(txn, values)
        swapped = {leg.position for leg in swap_legs(txn) or ()}
        moved = self._transfers(txn)
        for leg in txn.legs:
            if not _pooled(leg) or leg.position in moved:
                continue
            value = values[leg.position]
            if leg.position in fee_positions and leg.quantity < 0:  # a coin paid as a trade fee
                self._dispose(txn, leg, None if value is None else -value, _ZERO)
            elif leg.unit is not None and not leg.is_fee:  # a buy or a sell
                fee = shares.get(leg.position, _ZERO) if fee_known else None
                if leg.quantity > 0:
                    self._buy(txn, leg, value, fee)
                else:
                    self._dispose(txn, leg, None if value is None else -value, fee)
            elif leg.position in swapped:  # taken or given up in a swap, without a unit
                if leg.quantity > 0:
                    self._buy(txn, leg, value, _ZERO)
                else:
                    self._dispose(txn, leg, None if value is None else -value, _ZERO)
            elif leg.quantity > 0 and txn.income_kind is not None and not leg.is_fee:
                self._arrive(
                    _key(leg),
                    _Piece(leg.quantity, _ZERO, value)
                    if value is not None
                    else _Piece(leg.quantity, leg.quantity, _ZERO),
                )
            else:
                self.in_kind(_key(leg), leg.quantity)

    # A snapshot's drift.

    def drift_steps(self, txn: Txn) -> list[_Step]:
        """A snapshot's steps: its own day's, and one on each later day a posting it counted
        early is booked: for a sale before that day's transactions, for a buy at the
        snapshot's moment, after the postings it counted (they occurred by then)."""
        later = [leg for leg in txn.legs if _pooled(leg) and leg.day > txn.day]
        steps: list[_Step] = [
            (
                (txn.day, _AMONG, txn.occurred_at, _SNAPSHOT, txn.id, 0),
                lambda: self._snapshot(txn, later),
            )
        ]
        for n, leg in enumerate(later, 1):
            rank = _BEFORE if leg.quantity > 0 else _AMONG
            steps.append(
                (
                    (leg.day, rank, txn.occurred_at, _SNAPSHOT, txn.id, n),
                    lambda leg=leg: self._absorbed(txn, leg),
                )
            )
        return steps

    def _snapshot(self, txn: Txn, later: list[Leg]) -> None:
        """The snapshot's day: its drift less what it counted early, in kind, and each early
        count (minus a later leg): a buy's arrives of unknown cost, a sale's departs at
        average cost and its piece is kept for the sale's day. Arrivals first."""
        genuine: defaultdict[HoldingKey, Decimal] = defaultdict(Decimal)
        for leg in txn.legs:
            if _pooled(leg):
                genuine[_key(leg)] += leg.quantity
        moves: list[tuple[HoldingKey, Decimal, Leg | None]] = [
            (held, quantity, None) for held, quantity in genuine.items()
        ]
        moves += [(_key(leg), -leg.quantity, leg) for leg in later]
        for held, quantity, leg in sorted(moves, key=lambda move: move[1] < 0):
            if quantity > 0:
                self.in_kind(held, quantity)
            elif quantity < 0:
                piece = self._depart(held, -quantity)
                if leg is not None:
                    self.counted[txn.id, leg.position] = piece

    def _absorbed(self, txn: Txn, leg: Leg) -> None:
        """The day a posting the snapshot counted early is booked: the count is taken back.
        A sale's piece comes back; a buy's quantity leaves, its unknown part first."""
        held = _key(leg)
        if leg.quantity > 0:
            self._arrive(held, self.counted.pop((txn.id, leg.position)))
            return
        pool = self.pools[held]
        unknown = _ZERO
        if pool.quantity > 0 and pool.unknown > 0:
            unknown = min(pool.unknown, -leg.quantity)
        pool.quantity -= unknown
        pool.unknown -= unknown
        if not pool.quantity:
            pool.cost = _ZERO
        self.in_kind(held, leg.quantity + unknown)

    # The pool operations.

    def _take(self, key: HoldingKey, quantity: Decimal) -> _Piece:
        """Part of the pool towards zero (`quantity` signed as the pool, no larger), at its
        average cost, its unknown quantity in proportion."""
        pool = self.pools[key]
        whole = _Piece(pool.quantity, pool.unknown, pool.cost)
        piece = whole.scaled(quantity)
        pool.quantity -= piece.quantity
        pool.unknown -= piece.unknown
        pool.cost -= piece.cost
        return piece

    def _add(self, key: HoldingKey, piece: _Piece) -> None:
        pool = self.pools[key]
        pool.quantity += piece.quantity
        pool.unknown += piece.unknown
        pool.cost += piece.cost

    def _arrive(self, key: HoldingKey, piece: _Piece, cover: _Cover | None = None) -> None:
        """A positive piece into the pool. Into a short it first takes the short back towards
        zero, at the short's average: a buy (`cover`) realises that, an arrival in kind does
        not. What is left opens or adds to a long."""
        pool = self.pools[key]
        if pool.quantity < 0:
            covered = min(piece.quantity, -pool.quantity)
            short = self._take(key, -covered)
            part = piece.scaled(covered)
            if cover is not None:
                self._cover_sale(cover, key, short, part, covered / piece.quantity)
            piece = piece.minus(part)
        if piece.quantity:
            self._add(key, piece)

    def _depart(self, key: HoldingKey, quantity: Decimal) -> _Piece:
        """A positive quantity out of the pool at average cost, taken as a positive piece;
        past what a long holds, the rest is of unknown cost (the pool goes negative)."""
        pool = self.pools[key]
        taken = min(quantity, pool.quantity) if pool.quantity > 0 else _ZERO
        piece = self._take(key, taken) if taken else _Piece(_ZERO, _ZERO, _ZERO)
        rest = quantity - taken
        if rest:
            self._add(key, _Piece(-rest, -rest, _ZERO))
            piece = _Piece(quantity, piece.unknown + rest, piece.cost)
        return piece

    def in_kind(self, key: HoldingKey, quantity: Decimal) -> None:
        """An arrival in kind of unknown cost, or a departure in kind at average cost."""
        if quantity > 0:
            self._arrive(key, _Piece(quantity, quantity, _ZERO))
        elif quantity < 0:
            self._depart(key, -quantity)

    # The events.

    def _buy(self, txn: Txn, leg: Leg, value: Decimal | None, fee: Decimal | None) -> None:
        cost = _known(value, fee)
        piece = (
            _Piece(leg.quantity, _ZERO, cost)
            if cost is not None
            else _Piece(leg.quantity, leg.quantity, _ZERO)
        )
        self._arrive(_key(leg), piece, _Cover(txn, leg.day, value, fee))

    def _dispose(self, txn: Txn, leg: Leg, proceeds: Decimal | None, fee: Decimal | None) -> None:
        """A sale of the leg's quantity: from a long at average cost, listed with its realised
        figure; past zero, the rest opens or adds to a short at its proceeds less its fee."""
        key, quantity = _key(leg), -leg.quantity
        pool = self.pools[key]
        sold = min(quantity, pool.quantity) if pool.quantity > 0 else _ZERO
        net = _known(proceeds, None if fee is None else -fee)
        if sold:
            piece = self._take(key, sold)
            whole = sold == quantity
            part_proceeds = (
                proceeds if whole or proceeds is None else _round(proceeds * sold / quantity)
            )
            part_fee = fee if whole or fee is None else _round(fee * sold / quantity)
            part_net = _known(part_proceeds, None if part_fee is None else -part_fee)
            known = piece.known_share
            self.sales.append(
                Sale(
                    transaction_id=txn.id,
                    booking_date=leg.day,
                    key=key,
                    quantity=sold,
                    proceeds=part_proceeds,
                    cost=piece.cost,
                    realised=None if part_net is None else _round(part_net * known) - piece.cost,
                    fees=part_fee or _ZERO,
                    unknown_share=_round(1 - known),
                )
            )
            net = None if net is None or part_net is None else net - part_net
        rest = quantity - sold
        if rest:
            self._add(
                key,
                _Piece(-rest, _ZERO, -net) if net is not None else _Piece(-rest, -rest, _ZERO),
            )

    def _cover_sale(
        self, cover: _Cover, key: HoldingKey, short: _Piece, part: _Piece, share: Decimal
    ) -> None:
        """A buy taking back `short` (a negative piece) with `part` of what it bought: the
        short's proceeds less the buy's cost and fee, for the short's known share."""
        known = short.known_share
        fee = (
            None if cover.fee is None else (cover.fee if share == 1 else _round(cover.fee * share))
        )
        cost = (
            None
            if cover.value is None or fee is None or part.unknown
            else _round((part.cost - fee) * known)
        )
        proceeds = -short.cost
        self.sales.append(
            Sale(
                transaction_id=cover.txn.id,
                booking_date=cover.day,
                key=key,
                quantity=-short.quantity,
                proceeds=proceeds,
                cost=cost,
                realised=None
                if cost is None or fee is None
                else proceeds - cost - _round(fee * known),
                fees=fee or _ZERO,
                unknown_share=_round(1 - known),
            )
        )

    def _transfers(self, txn: Txn) -> set[int]:
        """The transfers in kind in the transaction: a security departing one pool and
        arriving at another. The departing pools' pieces move to the arriving pools by
        quantity; what arrives beyond what departed is of unknown cost. The positions of the
        legs moved."""
        by_instrument: defaultdict[UUID, list[Leg]] = defaultdict(list)
        for leg in txn.legs:
            if (
                _pooled(leg)
                and leg.unit is None
                and not leg.is_fee
                and not leg.drift
                and leg.quantity
            ):
                by_instrument[leg.instrument_id].append(leg)
        moved: set[int] = set()
        for legs in by_instrument.values():
            out = [leg for leg in legs if leg.quantity < 0]
            into = [leg for leg in legs if leg.quantity > 0]
            if not out or not into or len({_key(leg) for leg in legs}) < 2:
                continue
            pot = _Piece(_ZERO, _ZERO, _ZERO)
            for leg in out:
                piece = self._depart(_key(leg), -leg.quantity)
                pot = _Piece(
                    pot.quantity + piece.quantity,
                    pot.unknown + piece.unknown,
                    pot.cost + piece.cost,
                )
            arriving = sum((leg.quantity for leg in into), _ZERO)
            if arriving <= pot.quantity:  # what does not arrive departed in kind
                pot = pot.scaled(arriving)
            else:
                extra = arriving - pot.quantity
                pot = _Piece(arriving, pot.unknown + extra, pot.cost)
            for leg in into[:-1]:
                piece = pot.scaled(leg.quantity)
                self._arrive(_key(leg), piece)
                pot = pot.minus(piece)
            self._arrive(_key(into[-1]), pot)
            moved |= {leg.position for leg in legs}
        return moved

    def _split(self, txn: Txn) -> None:
        """A corporate action on one instrument: each pool's quantity changes by its legs,
        its unknown part in proportion, and its cost does not. One that empties a pool lets
        its cost leave, as a departure in kind does, and shares put into an empty pool are of
        unknown cost: nothing links a Trading 212 acquisition's fills (each is its own
        transaction), so the old shares' cost cannot follow them to the new."""
        changes: defaultdict[HoldingKey, Decimal] = defaultdict(Decimal)
        for leg in txn.legs:
            if _pooled(leg) and not leg.is_fee:
                changes[_key(leg)] += leg.quantity
        for key, change in changes.items():
            pool = self.pools[key]
            after = pool.quantity + change
            if not after:
                pool.unknown = pool.cost = _ZERO
            elif pool.quantity:
                pool.unknown = _proportion(pool.unknown, after, pool.quantity)
            else:
                pool.unknown = after
            pool.quantity = after

    def _action(self, txn: Txn, swap: list[Leg], values: dict[int, Decimal | None]) -> None:
        """A corporate action across instruments, as one step: what departs gives its cost
        to the arriving securities in proportion to their value (money departing costs its
        value), and the share that arrives as money is a sale of each departing security."""
        departing = [leg for leg in swap if leg.quantity < 0]
        arriving = [leg for leg in swap if leg.quantity > 0]
        securities = [leg for leg in arriving if _pooled(leg)]
        money = [leg for leg in arriving if leg.fiat]
        pieces = [
            (leg, self._depart(_key(leg), -leg.quantity)) for leg in departing if _pooled(leg)
        ]

        arrived = _total(values[leg.position] for leg in arriving)
        departed = _total(values[leg.position] for leg in departing)
        departed = None if departed is None else -departed
        if not departing:
            # Nothing departs to take a cost from: the securities arrive of unknown cost.
            for leg in securities:
                self._arrive(_key(leg), _Piece(leg.quantity, leg.quantity, _ZERO))
            return
        if arrived is None or departed is None or arrived == 0:
            # What arrives cannot be weighed: its cost is unknown, and so is the money's share.
            for leg in securities:
                self._arrive(_key(leg), _Piece(leg.quantity, leg.quantity, _ZERO))
            if money:
                only_money = len(money) == len(arriving)
                for leg, piece in pieces:
                    self.sales.append(
                        Sale(
                            transaction_id=txn.id,
                            booking_date=min(m.day for m in money),
                            key=_key(leg),
                            quantity=piece.quantity,
                            proceeds=None,
                            cost=piece.cost if only_money else None,
                            realised=None,
                            fees=_ZERO,
                            unknown_share=_round(1 - piece.known_share)
                            if only_money
                            else Decimal(1),
                        )
                    )
            return

        # The known cost of what departs, and the value of its unknown part.
        cost = sum((piece.cost for _, piece in pieces), _ZERO)
        unknown = _ZERO
        valued = {leg.position for leg, _ in pieces}
        for leg, piece in pieces:
            unknown += -(values[leg.position] or _ZERO) * (1 - piece.known_share)
        for leg in departing:
            if leg.position in valued:
                continue
            if leg.fiat:
                cost += -(values[leg.position] or _ZERO)
            else:  # a security without a pool (in snapshots mode): its cost is unknown
                unknown += -(values[leg.position] or _ZERO)
        unknown_share = unknown / departed if departed else _ZERO

        cash = sum((values[leg.position] or _ZERO for leg in money), _ZERO)
        for leg, piece in pieces:
            if not cash:
                break
            part = piece.scaled(_round_quantity(piece.quantity * cash / arrived))
            proceeds = _round(-(values[leg.position] or _ZERO) * cash / arrived)
            known = piece.known_share
            self.sales.append(
                Sale(
                    transaction_id=txn.id,
                    booking_date=min(m.day for m in money),
                    key=_key(leg),
                    quantity=part.quantity,
                    proceeds=proceeds,
                    cost=part.cost,
                    realised=_round(proceeds * known) - part.cost,
                    fees=_ZERO,
                    unknown_share=_round(1 - known),
                )
            )
            cost -= part.cost
        # What is left of the cost goes to the arriving securities by value; a security
        # arriving without a pool takes its share away with it.
        unpooled = any(not leg.fiat and not _pooled(leg) for leg in arriving)
        weight = arrived - cash
        left = cost
        for index, leg in enumerate(securities):
            value = values[leg.position] or _ZERO
            last = index == len(securities) - 1 and not unpooled
            share = left if last or not weight else _round(cost * value / weight)
            left -= share
            unknown_quantity = _proportion(unknown_share, leg.quantity, Decimal(1))
            self._arrive(_key(leg), _Piece(leg.quantity, unknown_quantity, share))


def _round_quantity(quantity: Decimal) -> Decimal:
    return quantity.quantize(_QUANTUM, rounding=ROUND_HALF_UP)


def _total(values: Iterable[Decimal | None]) -> Decimal | None:
    total = _ZERO
    for value in values:
        if value is None:
            return None
        total += value
    return total
