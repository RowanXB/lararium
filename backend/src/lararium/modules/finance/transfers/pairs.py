"""The pair relation (design §5.7): which own records could be one transfer's two sides.

It is computed once, set-wise, from the own records that can pair at all (a bank transfer,
or one naming a bank account or a card merchant, or one on an account a card merchant pays
into or whose type is funded by bank transfer, or an on-chain movement, or one the owner
paired) and the owner's decisions, and then read by matching, heal and review alike. It
depends only on the records and the decisions, never on which transfers exist, and nothing
matching writes changes it (re-pointing a contra, opening or dissolving a transfer, posting a
placeholder), so one computation holds for a whole heal pass.

A record naming an account family (a provider's move between its own accounts that doesn't
name the other one) pairs only within the family (account family identifier design §5.3,
owner's decisions 2026-11-27 and 2026-11-28): with a record on an account it names that
names the family back, or with one there naming nobody, and only when both are timed and at
most the near window apart. No other tier pairs it, so it is never an external top-up or
withdrawal. A record
naming nobody that is such a move's counterpart is that move's first: no shared payee's
record and no funding alone gives it another edge (_registry_edges), unless the owner
decided the two apart.

Where the source says which kind a movement is, that decides (account family identifier
design §5.9, owner's decisions 2026-11-27 and 2026-11-28): Trading 212's History CSV gives
an internal move empty Notes, and its record names the family; an external one a transaction
id or a bank account, and so does its API's type (a DEPOSIT or WITHDRAW, where an internal
move is a TRANSFER), and its record is outside the family (outside_family), never a family
move's counterpart however close in time to one, so it pairs with its payment as any deposit
does.

Where a record has several candidates of the same amount, two more rules apply
(account family identifier design §5.10 and §5.7, owner's decisions 2026-11-27;
_several): a group of interchangeable records, one side of which is alike, pairs in time
order (_twins), and stays whole; every other record pairs with the one of its candidates
that is, both timed, its only candidate of any tier time doesn't rule out (an untimed one
is never ruled out: its real time is unknown), within the near window, when it is that
one's only one too and the pair is takeable (_near_split)."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from lararium.core.settings_store import get_timezone
from lararium.core.timeutil import local_date
from lararium.modules.finance import models
from lararium.modules.finance.ledger import PostingInput
from lararium.modules.finance.system_accounts import SystemAccountKey
from lararium.modules.finance.transfers.contra import (
    LegFee,
    SourceRef,
    eligible_records,
    leg_fee_columns,
    names_source,
)
from lararium.modules.finance.transfers.settings import DEFAULTS, TransferSettings

# How strong the evidence is that two records are one transfer, strongest first: the
# owner paired them; both are the same on-chain movement, of one transaction, address and
# amount (hash_tier); each names the other's account; only one names the other's account,
# or a bank account the other's account is one of the holders of (the other is a bank
# transfer naming nobody, or names nobody on an account funded by bank transfer); only one
# prints the sort code of the other's account, and nothing else of it (the other names no
# bank account at all). Two records in different currencies that name each other's accounts
# are MUTUAL too (cross_currency_tier). Only this module compares the numbers; nothing
# stores them.
type Tier = Literal[1, 2, 3, 4, 5]
DECIDED: Tier = 1
HASH: Tier = 2
MUTUAL: Tier = 3
ONE_SIDED: Tier = 4
WEAK: Tier = 5

# Why the rule could not decide, apart from the status ("needs review"; PairRelation's
# review_reason): several candidates; a mutually identified one of another amount; or one
# candidate of the same amount that can't be taken by itself, refused only because no upload
# lists its days in full (account type catalog design §8.3 item 3).
ReviewReason = Literal["several_candidates", "amount_differs", "not_listed_in_full"]


@dataclass(frozen=True)
class Pairable:
    """An own record (contra.eligible_records) with what pairing reads."""

    id: UUID
    source: SourceRef
    account_id: UUID
    instrument_id: UUID
    quantity: Decimal  # signed: negative on the sending side
    occurred_at: datetime
    booking_date: date  # the window is counted in these
    holder: UUID | None  # the account its counterparty bank account is registered to
    bank_transfer: bool
    weak_holder: UUID | None = None  # the account its sort code alone names (weak_tier)
    names_account: bool = False  # it names a bank account, or prints part of one
    by_main_account: bool = False  # holder is its main account, for it names no bank account
    fiat: bool = False  # its instrument is a currency (cross_currency_tier)
    fee: LegFee | None = None  # the conversion fee its connector gives (conversion_postings)
    # The own accounts the card merchant it names pays into (contra.eligible_records'
    # holders); empty for any other record. Never `holder`: it doesn't identify the record.
    holders: frozenset[UUID] = frozenset()
    # The own accounts holding the bank account it names, when several share it
    # (contra.eligible_records' payee_holders, account type catalog design §8.1); empty for
    # any other record. Never `holder` (it identifies the record to the set, not to one
    # account), and apart from `holders`, which only card_tier reads.
    payee_holders: frozenset[UUID] = frozenset()
    # It names an account family (contra.eligible_records' family, account family identifier
    # design §5.2): `holder` is the family's one other account, or NULL with the other
    # accounts in `payee_holders` (two or more) or none at all.
    family: bool = False
    # Its source says the money went outside its account's family (contra.eligible_records'
    # outside_family, account family identifier design §5.9): never a family move's
    # counterpart (_family_pair).
    outside_family: bool = False
    # Its account's type lists bank transfer among the ways it is funded
    # (contra.eligible_records' funded_by_transfer): a deposit naming nobody there may be
    # one, though its source doesn't say (account type catalog design §8.2).
    funded_by_transfer: bool = False
    # Its occurred_at is a real instant (contra.eligible_records' timed): a connector's
    # record, or an imported row its file gives to the second. The coverage gate reads it,
    # of a receipt (_gate_day: a payment counts as timed only as a connector's record), and
    # the family rule, of both sides (_family_pair); a row giving only its date is stamped
    # 00:00.
    timed: bool = False
    # The time zone its time was read in (Transaction.occurred_tz): an imported row's
    # profile's, which a CSV row is booked on its time's date in. Only _gate_day reads it,
    # of a timed receipt; None reads the owner's.
    occurred_tz: str | None = None
    # The on-chain movement it is (contra.eligible_records' chain, tx_hash, chain_address),
    # and the own account the registry gives that address (address_holder): only hash_tier
    # reads them. None for a record that is no on-chain movement, or one at no address.
    chain: str | None = None
    tx_hash: str | None = None
    chain_address: str | None = None
    address_holder: UUID | None = None

    @property
    def sends(self) -> bool:
        return self.quantity < 0

    @property
    def identified(self) -> bool:
        """Its counterparty bank account is registered to another own account."""
        return self.holder is not None and self.holder != self.account_id


def counterpart_bounds(record: Pairable, settings: TransferSettings) -> tuple[date, date]:
    """The booking dates the record's counterpart may have (Decision 4;
    queries.counterpart_window in SQL): the receiving side's from `before` calendar days
    before to `after` after the sending side's, both included. Counted in booking dates,
    not instants: a statement row carries only its date (00:00), so an instant window
    would lose up to a day of it, in one direction only."""
    before = timedelta(days=settings.window_before.days)
    after = timedelta(days=settings.window_after.days)
    if record.sends:
        return record.booking_date - before, record.booking_date + after
    return record.booking_date - after, record.booking_date + before


def _may_be_transfer(x: Pairable) -> bool:
    """Whether a record can be the side of a registry pair that doesn't name the other's
    account (registry_tier asks it of an unidentified one only): it is marked a bank
    transfer, or it is on an account funded by bank transfer and names nobody: no own
    account, no card merchant, no bank account (_card_receiver's test without its "from a
    connection" clause)."""
    return x.bank_transfer or _funded_only(x)


def _funded_only(x: Pairable) -> bool:
    """Whether the record is a transfer's possible side through its account's funding alone
    (_may_be_transfer's second arm): not marked a bank transfer, naming nobody, on an
    account funded by bank transfer."""
    return (
        not x.bank_transfer
        and x.funded_by_transfer
        and x.holder is None
        and not x.holders
        and not x.names_account
    )


def _names_held(x: Pairable, other: Pairable) -> bool:
    """Whether x names a bank account several own accounts hold, other's account among
    them, and other, identifying no account, may be a transfer (_may_be_transfer): the
    one-sided evidence of a payee shared by several accounts (account type catalog design
    §8.1). The set decides only which accounts may hold the other side."""
    return other.account_id in x.payee_holders and not other.identified and _may_be_transfer(other)


def _names_nobody(x: Pairable) -> bool:
    """Whether the record names nobody: no own account, no card merchant, no bank account
    (a shared one included), no account family."""
    return x.holder is None and not x.holders and not x.payee_holders and not x.names_account


def _family_pair(x: Pairable, other: Pairable, near_window: timedelta) -> bool:
    """Whether x, naming an account family, and other may be one move within the family
    (account family identifier design §5.3 item 2): other is on an account x names (its
    holder, or one of its set), either names the family back, x's account among those it
    names, or names nobody, its source not saying it went outside the family
    (outside_family, §5.9); and both are timed (a connector's record, or an imported row
    timed to the second) with their instants at most `near_window` apart. A source books an
    internal move on both sides at about the same instant (every real Trading 212 move did,
    to the second; owner, 2026-11-28), so a family move whose other side hasn't arrived yet
    (a Cash ISA file not uploaded) takes no other move of the same amount days away; where
    the source says the record went outside the family, that decides, however near it is."""
    if not x.family or not (other.account_id == x.holder or other.account_id in x.payee_holders):
        return False
    if other.family:
        named = x.account_id == other.holder or x.account_id in other.payee_holders
    else:
        named = _names_nobody(other) and not other.outside_family
    return (
        named and x.timed and other.timed and abs(x.occurred_at - other.occurred_at) <= near_window
    )


def _family_allows(r: Pairable, c: Pairable, near_window: timedelta) -> bool:
    """Whether the family rule lets two records pair, in any tier: always when neither
    names a family; else only as _family_pair takes them, both timed and within the near
    window (owner, 2026-11-28), whatever their amounts or currencies."""
    if not (r.family or c.family):
        return True
    return _family_pair(r, c, near_window) or _family_pair(c, r, near_window)


def registry_tier(
    r: Pairable, c: Pairable, near_window: timedelta = DEFAULTS.near_window
) -> Tier | None:
    """The tier the registry gives two records of opposite sign, in the same instrument,
    the receiving one in the sending one's window, or None when it doesn't pair them: they
    must be on different accounts, at least one identified, each identified one naming the
    other's account and each other one a bank transfer, or a record naming nobody on an
    account funded by bank transfer (_may_be_transfer); or one names a bank account the
    other's account is one of the holders of, and the other identifies no account and may
    be a transfer (_names_held: ONE_SIDED). A record naming a bank account several own
    accounts hold says where its money went: its other side is on one of them, or there is
    none. A sub-account's move, identified by its main account alone, takes no other one
    that names a bank account its own account holds no part of: such a move prints none on
    either side, so that row is a payment to or from somebody else's account (transfer
    evidence design §5.2). A record naming a card merchant (holders) is none of these tiers'
    (card_tier pairs it). Decisions are not considered.

    A record naming an account family pairs by the family rule alone (account family
    identifier design §5.3, owner's decisions 2026-11-27 and 2026-11-28), and only within
    `near_window` (_family_pair): MUTUAL with a family move on the one account it names that
    names its account back; ONE_SIDED with any other family move or record naming nobody
    that _family_pair takes; with nothing else, whatever either is marked."""
    if c.account_id == r.account_id:
        return None
    if r.family or c.family:
        if not _family_allows(r, c, near_window):
            return None
        if r.family and c.family and r.holder == c.account_id and c.holder == r.account_id:
            return MUTUAL
        return ONE_SIDED
    if r.holders or c.holders:
        return None
    for x, other in ((r, c), (c, r)):
        if x.payee_holders and other.account_id not in x.payee_holders:
            return None
    if _names_held(r, c) or _names_held(c, r):
        return ONE_SIDED
    if not (r.identified or c.identified):
        return None
    for x, other in ((r, c), (c, r)):
        if x.identified and x.holder != other.account_id:
            return None
        if not x.identified and not _may_be_transfer(x):
            return None
        if (
            x.by_main_account
            and not other.identified
            and other.names_account
            and x.account_id not in other.payee_holders
        ):
            return None
    return MUTUAL if r.identified and c.identified else ONE_SIDED


def _names_weakly(w: Pairable, other: Pairable) -> bool:
    """Whether w's sort code alone names the other's account, and the other names no bank
    account at all: a payment to someone else's account at that bank can't pair with an
    unrelated receipt there that names its sender's account (transfer evidence design
    §5.3)."""
    return w.weak_holder == other.account_id and not other.names_account


def weak_tier(r: Pairable, c: Pairable) -> Tier | None:
    """The tier a sort code alone gives two records as registry_tier takes them, or None
    when it doesn't pair them: they must be on different accounts, neither identified, both
    bank transfers, and one's sort code alone naming the other's account, which names no
    bank account at all. Weak evidence never identifies a record, so it pairs only records
    that are both there. A record naming an account family is never this tier's (it pairs
    only within its family, registry_tier). Decisions are not considered."""
    if c.account_id == r.account_id or r.identified or c.identified:
        return None
    if r.family or c.family:
        return None
    if not (r.bank_transfer and c.bank_transfer) or r.holders or c.holders:
        return None
    return WEAK if _names_weakly(r, c) or _names_weakly(c, r) else None


def cross_currency_tier(r: Pairable, c: Pairable) -> Tier | None:
    """The tier two records in different currencies get (eToro design §5.12), or None
    when they don't pair: on different accounts, both identified, each naming the other's
    account, of opposite sign, and in two different currencies. Amounts are not compared
    (the rate isn't known in advance), which is why both must name the other; time and
    uniqueness are the caller's (_cross_currency_edges). Decisions are not considered.

    It is not eToro's alone: any two own accounts in currencies whose records name each
    other's account pair this way. A row imported from a file giving dates only is stamped
    00:00, so for two such rows the near window (minutes) amounts to the same booking
    date."""
    if c.account_id == r.account_id or not (r.identified and c.identified):
        return None
    if r.holders or c.holders:
        return None
    if r.holder != c.account_id or c.holder != r.account_id or r.sends == c.sends:
        return None
    if not (r.fiat and c.fiat) or r.instrument_id == c.instrument_id:
        return None
    return MUTUAL


def hash_tier(r: Pairable, c: Pairable) -> Tier | None:
    """The tier two on-chain movements get (Bitcoin wallet design §5.8), or None when they
    don't pair: the same chain, transaction hash and address, on different accounts, in one
    instrument, of opposite and equal amounts; and the registry doesn't disagree: the
    address is registered to no account, or to the receiving record's. When it is another
    account's, the owner's registration says where that address's money goes, and the
    engine acts on it (a placeholder on a manual account, say): the registry wins. The
    booking window does not apply (an exchange applies a withdrawal hours before its block),
    nor does uniqueness (the caller's: pair_relation). Decisions are not considered."""
    if r.chain is None or r.tx_hash is None or r.chain_address is None:
        return None
    if (r.chain, r.tx_hash, r.chain_address) != (c.chain, c.tx_hash, c.chain_address):
        return None
    if r.account_id == c.account_id or r.instrument_id != c.instrument_id:
        return None
    if r.quantity == 0 or r.quantity != -c.quantity:
        return None
    receiving = c if r.sends else r
    if receiving.address_holder not in (None, receiving.account_id):
        return None
    return HASH


def _card_payer(x: Pairable) -> bool:
    """A connector's record naming a card merchant that pays into own accounts."""
    return bool(x.holders) and x.holder is None and x.source[0] == "connection"


def _card_receiver(x: Pairable) -> bool:
    """A connector's record that could be a card payment's other side: naming no own
    account, no card merchant, no bank account and no account family (a Trading 212 DEPOSIT
    or WITHDRAW; a family move names someone, account family identifier design §5.3)."""
    return (
        x.source[0] == "connection"
        and x.holder is None
        and not x.holders
        and not x.names_account
        and not x.family
    )


def card_tier(r: Pairable, c: Pairable, window: timedelta) -> Tier | None:
    """The tier a card payment and a deposit get (eToro design §5.12, Monzo card deposits),
    or None when they don't pair: one (the payer) names a card merchant whose holders
    include the other's account; the other names nobody; same instrument, opposite signs and
    equal amounts; occurred_at at most `window` apart. Uniqueness is the caller's
    (card_partners). Decisions are not considered.

    ONE_SIDED, for the shape of its evidence: one side names the other's account (as one of
    the merchant's), the other names nobody. The value never competes with the same-amount
    tiers' (pair_relation keeps these pairs apart, as it does cross-currency ones), so it
    sets no precedence: a record any of those tiers pairs is never this one's.

    Both must be connectors' records. This rests on an assumption, not a check: that a
    connector's record carries a real time of day (Monzo's and Trading 212's do, to the
    second). An imported row from a file giving dates only is stamped 00:00 (its time_unit
    decides nothing here; only the coverage gate reads it, _gate_day), and a payment just
    after midnight would otherwise pair with it by coincidence, so such rows are paired by
    hand. An account whose connector posts date-only times (00:00), registered as a holder,
    could still pair by that coincidence at midnight."""
    if r.account_id == c.account_id or r.instrument_id != c.instrument_id:
        return None
    if r.sends == c.sends or r.quantity != -c.quantity:
        return None
    if abs(r.occurred_at - c.occurred_at) > window:
        return None
    for payer, other in ((r, c), (c, r)):
        if _card_payer(payer) and other.account_id in payer.holders and _card_receiver(other):
            return ONE_SIDED
    return None


def card_partners(
    records: Sequence[Pairable],
    window: timedelta,
    apart: Callable[[Pairable, Pairable], bool],
    taken: Collection[UUID],
) -> tuple[dict[UUID, frozenset[UUID]], dict[UUID, UUID]]:
    """(candidates, partners) of card_tier: each record's candidates no decision keeps
    `apart`, both ways round; and the pairs (both ways round) of records that are each
    other's only candidate, neither `taken` (paired, or a candidate, in another tier: an
    exact tier's or across currencies). Uniqueness is across all of a payer's holder
    accounts, and across all card payments for a deposit. A payer meets the receivers on
    each holder account in its instrument of its opposite amount, sorted by time."""
    edges = _Edges()
    receivers: dict[tuple[UUID, UUID, Decimal], list[Pairable]] = defaultdict(list)
    for x in records:
        if _card_receiver(x):
            receivers[(x.account_id, x.instrument_id, x.quantity)].append(x)
    by_time = {
        key: sorted(found, key=lambda x: (x.occurred_at, x.id)) for key, found in receivers.items()
    }
    moments = {key: [x.occurred_at for x in found] for key, found in by_time.items()}
    for s in records:
        if not _card_payer(s):
            continue
        for holder in s.holders:
            key = (holder, s.instrument_id, -s.quantity)
            found, times = by_time.get(key), moments.get(key)
            if found is None or times is None:
                continue
            earliest, latest = s.occurred_at - window, s.occurred_at + window
            for c in found[bisect_left(times, earliest) : bisect_right(times, latest)]:
                if card_tier(s, c, window) is not None and not apart(s, c):
                    edges.add(s.id, c.id, ONE_SIDED)
    candidates = {r: frozenset(found) for r, found in edges.tiers.items()}
    partners: dict[UUID, UUID] = {}
    for r, found in candidates.items():
        if len(found) != 1 or r in taken:
            continue
        [c] = found
        if candidates.get(c) == frozenset({r}) and c not in taken:
            partners[r] = c
    return candidates, partners


class PairSide(Protocol):
    """What deciding a settlement reads of a record (Pairable, or a record the owner pairs:
    queries.load_pair_side)."""

    @property
    def account_id(self) -> UUID: ...
    @property
    def instrument_id(self) -> UUID: ...
    @property
    def quantity(self) -> Decimal: ...  # signed: negative on the sending side
    @property
    def fiat(self) -> bool: ...
    @property
    def fee(self) -> LegFee | None: ...


def leg_fees(*records: PairSide) -> list[LegFee]:
    """The conversion fees the records' connectors give (Pairable.fee), those that have one."""
    return [x.fee for x in records if x.fee is not None]


def _conversion_fee(
    sent: tuple[UUID, Decimal], received: tuple[UUID, Decimal], fees: Sequence[LegFee]
) -> tuple[bool, LegFee | None]:
    """(fits, fee): the fee a conversion of `sent` (instrument, amount) into `received`
    takes, None for none (no leg has one, or it is 0); fits is False when none can be (both
    legs have one, or it is in a third currency, or not less than the leg's amount in its
    currency: a data error)."""
    charged = [fee for fee in fees if fee.amount != 0]
    if not charged:
        return True, None
    if len(charged) > 1:
        return False, None
    [fee] = charged
    amounts = dict((sent, received))
    if fee.instrument_id not in amounts or fee.amount >= amounts[fee.instrument_id]:
        return False, None
    return True, fee


def _difference_fits(
    sent: tuple[UUID, Decimal], received: tuple[UUID, Decimal], fees: Sequence[LegFee]
) -> bool:
    """Whether the difference between `sent` and `received`, in one instrument, can be a
    fee: the receiving side is smaller, and the legs' fees, if any, are in that instrument
    and come to no more than the difference (the whole difference is the fee either way)."""
    (instrument_id, sent_amount), (_, received_amount) = sent, received
    charged = [fee for fee in fees if fee.amount != 0]
    return (
        received_amount < sent_amount
        and all(fee.instrument_id == instrument_id for fee in charged)
        and sum((fee.amount for fee in charged), Decimal(0)) <= sent_amount - received_amount
    )


def settlement_fits(
    sent: tuple[UUID, Decimal], received: tuple[UUID, Decimal], fees: Sequence[LegFee]
) -> bool:
    """Whether conversion_postings gives a settlement of `sent` into `received`."""
    if sent[0] == received[0]:
        return _difference_fits(sent, received, fees)
    return _conversion_fee(sent, received, fees)[0]


def conversion_postings(
    sent: tuple[UUID, Decimal],
    received: tuple[UUID, Decimal],
    fees: Sequence[LegFee],
    *,
    in_transit: UUID,
    unassigned: UUID,
) -> list[PostingInput] | None:
    """The postings of the settlement of a transfer whose sides differ: `sent` (instrument,
    amount) left one own account and `received` arrived on the other, both through In
    transit, and the legs' fees (`fees`) give its fee, if any. On In transit, so it nets to
    zero there in each currency. None when no settlement fits (settlement_fits).

    In two currencies, the conversion (eToro design §5.12): the sent amount converted into
    the received one at their rate, the price carried by the sent currency's posting (which
    ledger._weight weighs in the received one), and the fee F, flagged as a fee, against
    Unassigned. A fee in the received currency was taken after the conversion, so the sent
    amount bought the received one plus F; one in the sent currency, before it, so only the
    sent amount less F was converted.

    In one currency, of a smaller received amount (a deposit net of a platform fee, which
    only the owner pairs): the difference, flagged as a fee, against Unassigned."""
    (sent_id, sent_amount), (received_id, received_amount) = sent, received
    if not settlement_fits(sent, received, fees):
        return None
    if sent_id == received_id:
        difference = sent_amount - received_amount
        return [
            PostingInput(in_transit, sent_id, -difference, is_fee=True),
            PostingInput(unassigned, sent_id, difference),
        ]
    _, fee = _conversion_fee(sent, received, fees)
    converted, bought = sent_amount, received_amount
    if fee is not None:
        if fee.instrument_id == received_id:
            bought += fee.amount
        else:
            converted -= fee.amount
    postings = [
        PostingInput(
            in_transit,
            sent_id,
            -converted,
            price_per_unit=bought / converted,
            price_instrument_id=received_id,
        ),
        PostingInput(in_transit, received_id, bought),
    ]
    if fee is not None:
        postings += [
            PostingInput(in_transit, fee.instrument_id, -fee.amount, is_fee=True),
            PostingInput(unassigned, fee.instrument_id, fee.amount),
        ]
    return postings


def settles(r: PairSide, c: PairSide) -> bool:
    """Whether a transfer of the two records needs a settlement (conversion_postings): they
    differ in instrument or amount."""
    return r.instrument_id != c.instrument_id or r.quantity != -c.quantity


def owner_pair_refusal(r: PairSide, c: PairSide) -> str | None:
    """Why the owner can't pair the two records as one transfer, or None when they can
    (eToro design §5.12): on different accounts, and either in one instrument of opposite,
    equal amounts, or both in currencies, of opposite sign, differing in currency or in
    amount with a settlement that fits (the receiving side not larger, a leg's fee no more
    than the difference or a conversion's)."""
    if r.account_id == c.account_id:
        return "the two records are on the same account"
    if not settles(r, c):
        return None
    if (r.quantity < 0) == (c.quantity < 0):
        return "the two records are in the same direction"
    if not (r.fiat and c.fiat):
        if r.instrument_id != c.instrument_id:
            return "the two records are in different instruments, not both currencies"
        return "the two records are not of opposite and equal amounts, and not in a currency"
    sent, received = (r, c) if r.quantity < 0 else (c, r)
    sent_side = (sent.instrument_id, -sent.quantity)
    received_side = (received.instrument_id, received.quantity)
    if sent.instrument_id == received.instrument_id and received.quantity > -sent.quantity:
        return "the receiving side is larger than the sending side"
    if not settlement_fits(sent_side, received_side, leg_fees(r, c)):
        return "the fee its connector gives does not fit the two records' amounts"
    return None


@dataclass(frozen=True)
class Known:
    """What the ledger knows of manual accounts' own rows (design §5.8, "An unrelated row
    can stand in"): per account and instrument, the first day committed imports list in
    full (M2's complete_from). A connected account's history is known from its
    connection, so it isn't in `manual`. `zone`: the owner's time zone, which a timed
    payment's day is taken in for a receipt read in no zone of its own (_gate_day); None,
    as in a Known built by hand, relaxes nothing."""

    manual: frozenset[UUID]
    first_full_day: Mapping[tuple[UUID, UUID], date]
    zone: ZoneInfo | None = None

    def holds_from(self, record: Pairable, earliest: date) -> bool:
        """Whether the ledger would hold the record's account's own row on a day from
        earliest on, if there were one: always for a connected account; for a manual one,
        from the first day its imports list in full. Before it the row may be inside the
        account's opening, never imported, and an unrelated row taken for it would never
        be found out. After the last day imported, one would be: the next statement brings
        the real row, and the two go to review."""
        return self.holds_account(record.account_id, record.instrument_id, earliest)

    def holds_account(self, account_id: UUID, instrument_id: UUID, earliest: date) -> bool:
        """holds_from for any row in the instrument on the account, as for a holder of a
        held payee whose row was not found (_one_sided_known)."""
        if account_id not in self.manual:
            return True
        first = self.first_full_day.get((account_id, instrument_id))
        return first is not None and first <= earliest


# The first day an import not yet committed would list in full: (account, instrument, day).
type Listing = tuple[UUID, UUID, date]


async def _load_known(session: AsyncSession, listing: Collection[Listing]) -> Known:
    a, b, r = models.Account, models.ImportBatch, models.ImportRow
    manual = frozenset(
        # Own records are never on a system account, so these needn't be left out.
        await session.scalars(select(a.id).where(a.source_connection_id.is_(None)))
    )
    first_full_day: dict[tuple[UUID, UUID], date] = {}
    # A batch speaks only for the instruments it has live rows in (M2's Decision 16). One
    # that lists in full from its account's opening speaks for all time before it too:
    # nothing exists before an account opens. The opening is its statement's stated one, or
    # the account's own opened_on (account type catalog design §8.3 item 2).
    s = models.ImportStatement
    from_opening = func.bool_or(
        or_(b.complete_from == s.account_opened_on, b.complete_from <= a.opened_on)
    )
    for account_id, instrument_id, first, opened in await session.execute(
        select(b.account_id, r.instrument_id, func.min(b.complete_from), from_opening)
        .join(r, r.batch_id == b.id)
        .join(a, a.id == b.account_id)
        .outerjoin(s, s.batch_id == b.id)
        .where(
            b.status == "committed",
            b.complete_from.is_not(None),
            r.kind == "statement",
            r.status.in_(("committed", "duplicate")),
        )
        .group_by(b.account_id, r.instrument_id)
    ):
        assert instrument_id is not None and first is not None
        first_full_day[(account_id, instrument_id)] = date.min if opened else first
    for account_id, instrument_id, first in listing:
        key = (account_id, instrument_id)
        first_full_day[key] = min(first, first_full_day.get(key, first))
    return Known(manual, first_full_day, await get_timezone(session))


@dataclass(frozen=True)
class _Decisions:
    rejected: frozenset[SourceRef]
    never: frozenset[tuple[SourceRef, SourceRef]]  # as stored, either way round
    paired: tuple[tuple[SourceRef, SourceRef], ...]

    def apart(self, r: Pairable, c: Pairable) -> bool:
        """Whether a decision keeps the two apart: either is rejected, or they are never
        to pair."""
        return (
            r.source in self.rejected
            or c.source in self.rejected
            or (r.source, c.source) in self.never
            or (c.source, r.source) in self.never
        )


async def _load_decisions(session: AsyncSession) -> _Decisions:
    d = models.TransferDecision
    rejected: set[SourceRef] = set()
    never: set[tuple[SourceRef, SourceRef]] = set()
    paired: list[tuple[SourceRef, SourceRef]] = []
    for row in await session.execute(
        select(d.kind, d.subject_kind, d.subject_ref, d.other_kind, d.other_ref)
    ):
        subject: SourceRef = (row.subject_kind, row.subject_ref)
        if row.kind == "reject":
            rejected.add(subject)
        elif row.kind == "never_pair":
            never.add((subject, (row.other_kind, row.other_ref)))
        else:
            paired.append((subject, (row.other_kind, row.other_ref)))
    return _Decisions(frozenset(rejected), frozenset(never), tuple(paired))


async def _load_records(
    session: AsyncSession,
    system: Mapping[SystemAccountKey, UUID],
    decisions: _Decisions,
    excluding: Collection[UUID],
) -> list[Pairable]:
    """The own records that can pair at all: those a bank transfer, naming a bank
    account, a card merchant or an own account by its number (the registry's), those on an
    account a card merchant pays into (card_tier's other side) or funded by bank transfer
    (registry_tier's, _may_be_transfer), those on-chain (hash_tier's), and those the owner
    paired. (A record on an account holding a shared payee bank account pairs with one
    naming it only if it may be a transfer, so it is among those already.)"""
    e = eligible_records(system)
    t = models.Transaction
    h = models.AccountIdentifierHolder
    decided = {source for pair in decisions.paired for source in pair}
    decided_ids = (
        select(t.id).where(or_(*(names_source(t, source) for source in decided)))
        if decided
        else None
    )
    fee_instrument_id, fee_amount = leg_fee_columns(e.c.transaction_id)
    i = aliased(models.Instrument, name="record_instrument")
    fiat = select(i.kind == "fiat").where(i.id == e.c.instrument_id).scalar_subquery()
    can_pair = [
        e.c.bank_transfer,
        e.c.counterparty_identifier_id.is_not(None),
        e.c.holder.is_not(None),
        e.c.account_id.in_(select(h.account_id).where(h.kind == "card_merchant")),
        e.c.funded_by_transfer,
        # An on-chain movement: a wallet's receipt names nobody, and only its hash pairs it.
        e.c.tx_hash.is_not(None),
    ]
    if decided_ids is not None:
        can_pair.append(e.c.transaction_id.in_(decided_ids))
    query = select(
        e.c.transaction_id,
        e.c.source_kind,
        e.c.source_ref,
        e.c.account_id,
        e.c.instrument_id,
        e.c.quantity,
        e.c.occurred_at,
        e.c.booking_date,
        e.c.holder,
        e.c.bank_transfer,
        e.c.weak_holder,
        e.c.names_account,
        e.c.by_main_account,
        e.c.holders,
        e.c.payee_holders,
        e.c.family,
        e.c.outside_family,
        e.c.funded_by_transfer,
        e.c.timed,
        e.c.occurred_tz,
        e.c.chain,
        e.c.tx_hash,
        e.c.chain_address,
        e.c.address_holder,
        fiat.label("fiat"),
        fee_instrument_id.label("fee_instrument_id"),
        fee_amount.label("fee_amount"),
    ).where(or_(*can_pair))
    if excluding:
        query = query.where(e.c.transaction_id.not_in(list(excluding)))
    return [
        Pairable(
            id=row.transaction_id,
            source=(row.source_kind, row.source_ref),
            account_id=row.account_id,
            instrument_id=row.instrument_id,
            quantity=row.quantity,
            occurred_at=row.occurred_at,
            booking_date=row.booking_date,
            holder=row.holder,
            bank_transfer=row.bank_transfer,
            weak_holder=row.weak_holder,
            names_account=row.names_account,
            by_main_account=row.by_main_account,
            holders=frozenset(row.holders or ()),
            payee_holders=frozenset(row.payee_holders or ()),
            family=row.family,
            outside_family=row.outside_family,
            funded_by_transfer=row.funded_by_transfer,
            timed=row.timed,
            occurred_tz=row.occurred_tz,
            chain=row.chain,
            tx_hash=row.tx_hash,
            chain_address=row.chain_address,
            address_holder=row.address_holder,
            fiat=bool(row.fiat),
            fee=(
                None
                if row.fee_instrument_id is None
                else LegFee(row.fee_instrument_id, row.fee_amount)
            ),
        )
        for row in await session.execute(query)
    ]


@dataclass
class _Edges:
    """Pairs of records, both ways round."""

    tiers: dict[UUID, dict[UUID, Tier]] = field(default_factory=lambda: defaultdict(dict))

    def add(self, r: UUID, c: UUID, tier: Tier) -> None:
        for a, b in ((r, c), (c, r)):
            known = self.tiers[a].get(b)
            if known is None or tier < known:
                self.tiers[a][b] = tier


class _Timeline:
    """Records sorted by booking date, to find those inside a window."""

    def __init__(self, records: Iterable[Pairable]) -> None:
        self._records = sorted(records, key=lambda x: (x.booking_date, x.occurred_at, x.id))
        self._dates = [x.booking_date for x in self._records]

    def between(self, earliest: date, latest: date) -> list[Pairable]:
        """Those booked from earliest to latest, both included."""
        return self._records[bisect_left(self._dates, earliest) : bisect_right(self._dates, latest)]


def _gate_day(record: Pairable, other: Pairable, settings: TransferSettings, known: Known) -> date:
    """The first day the coverage gate asks the ledger to hold `other`, the counterpart
    found by amount and date of `record` (the side that names the other's account): the
    start of record's window (counterpart_bounds). A receipt does not come before its
    payment (account type catalog design §8.3 item 4): when record sends and is a
    connector's record (its time the instant the money left) and other is an imported row
    timed to the second, received no earlier than that instant less the near window, it is
    that instant's day in other's booking frame, if later. The window starts a day early
    only because a date-only statement can date a payment after the money left, which such
    a payment can't. An imported sender never counts, even timed to the second: its time
    may be a posting time (OFX's DTPOSTED), after the money left. This only ever lets the
    gate take a pair: the window and tiers are unchanged, and nothing else reads `timed`.

    Other's booking frame is the zone its time was read in (occurred_tz, else the owner's):
    a CSV row is booked on its time's date there, as a Cash ISA row on its UTC date. The
    imports' listed days are its booking dates, so the instant's day is taken there: in the
    owner's, a payment at 00:30 in London in summer would be asked from the day after the
    UTC day its real receipt is booked on. An OFX row is booked on the date its DTPOSTED
    writes, in that offset, which may not be occurred_tz's: where other's own booking date
    shows its frame a day behind, the day is a day earlier (never later)."""
    earliest = counterpart_bounds(record, settings)[0]
    sent = record.occurred_at - settings.near_window
    if (
        known.zone is not None
        and record.sends
        and record.source[0] == "connection"
        # An imported row (or one previewed as it, preview_match), not a connector's record.
        and other.timed
        and other.source[0] != "connection"
        and other.occurred_at >= sent
    ):
        frame = known.zone if other.occurred_tz is None else ZoneInfo(other.occurred_tz)
        behind = min(other.booking_date - local_date(other.occurred_at, frame), timedelta(0))
        return max(earliest, local_date(sent, frame) + behind)
    return earliest


def _family_known(s: Pairable, c: Pairable, settings: TransferSettings, known: Known) -> bool:
    """The coverage gate for a pair with a family record (controller's ruling, 2026-11-27,
    on #48's rule): every account a family side names (its holder, or its set) is held,
    the one the other record is on from _gate_day's day and every other manual one from the
    start of that side's window. A family record identified to one account (a family of two)
    is so gated as any identified record is, on that account. The family record's own
    account is never asked, nor is a side guessed to be the identified one."""
    for x, y in ((s, c), (c, s)):
        if not x.family:
            continue
        named = x.payee_holders if x.holder is None else x.payee_holders | {x.holder}
        start = counterpart_bounds(x, settings)[0]
        gate = _gate_day(x, y, settings, known)
        if not all(
            known.holds_account(h, y.instrument_id, gate if h == y.account_id else start)
            for h in named
        ):
            return False
    return True


def _one_sided_known(s: Pairable, c: Pairable, settings: TransferSettings, known: Known) -> bool:
    """Design §5.8: an identified record's counterpart found by amount and date (one naming
    nobody) is taken automatically only if the identified record's window doesn't start
    before the days the counterpart's account's imports list (Known.holds_from): there the
    real row may be inside the opening, and an unrelated one stand in for it for good. A
    timed receipt is asked only from its payment's day (_gate_day). A pair it refuses is
    still a candidate, one that can't be taken by itself (PairRelation.untakeable). The
    record naming a bank account the other's account holds (_names_held) is the identified
    one here. Whichever side is identified, every holder of a bank account either side
    names (payee_holders) is held to the gate from the start of that side's window: the
    real row may be on any of them, inside its opening. Only the holder the other record is
    on is asked from _gate_day's day instead: a timed receipt's evidence is about its own
    account alone. A pair with a family record is gated by the accounts the family side
    names (_family_known)."""
    if s.family or c.family:
        return _family_known(s, c, settings, known)
    if s.identified or c.identified:
        identified, other = (s, c) if s.identified else (c, s)
    else:
        identified, other = (s, c) if _names_held(s, c) else (c, s)
    if not known.holds_from(other, _gate_day(identified, other, settings, known)):
        return False
    for x, y in ((s, c), (c, s)):
        if x.payee_holders:
            start = counterpart_bounds(x, settings)[0]
            gate = _gate_day(x, y, settings, known)
            if not all(
                known.holds_account(h, y.instrument_id, gate if h == y.account_id else start)
                for h in x.payee_holders
            ):
                return False
    return True


def _weak_known(s: Pairable, c: Pairable, settings: TransferSettings, known: Known) -> bool:
    """The same gate for a weak pair (weak_tier), from the record whose sort code names the
    other's account: its counterpart, found by amount and date, is taken automatically only
    where the ledger would hold the real one."""
    w, other = (s, c) if _names_weakly(s, c) else (c, s)
    return known.holds_from(other, _gate_day(w, other, settings, known))


def _same_amount(
    records: list[Pairable], settings: TransferSettings
) -> Iterator[tuple[Pairable, Pairable]]:
    """Each sender with each receiver in its instrument of its opposite amount booked in
    its window (counterpart_bounds): the pairs the same-amount tiers are asked about."""
    receivers: dict[tuple[UUID, Decimal], list[Pairable]] = defaultdict(list)
    for x in records:
        if not x.sends:
            receivers[(x.instrument_id, x.quantity)].append(x)
    by_amount = {key: _Timeline(found) for key, found in receivers.items()}
    for s in records:
        if not s.sends:
            continue
        timeline = by_amount.get((s.instrument_id, -s.quantity))
        for c in timeline.between(*counterpart_bounds(s, settings)) if timeline else ():
            yield s, c


def _registry_edges(
    records: list[Pairable],
    settings: TransferSettings,
    decisions: _Decisions,
    known: Known,
    carded: Collection[UUID] = (),
) -> tuple[_Edges, _Edges, set[frozenset[UUID]]]:
    """(same amount, another amount, refused) pairs the registry gives. Of the same amount,
    both tiers, and, where the registry gives none, a weak one; `refused`, those of them the
    coverage gate refuses to take automatically (_one_sided_known, _weak_known), which stay
    candidates all the same. Of another amount, only mutually identified ones (Ruling 8: a
    payment naming nobody is no evidence of a differing transfer), and a family move's only
    as the family rule allows (_family_allows: a move a day away is none). Card evidence comes
    first: a record with a card payment's candidate (`carded`, card_partners') gets no edge
    through its account's funding alone (_funded_only), so a card top-up stays the card
    payment's.

    Family evidence comes first too (account family identifier design §5.3 item 3): a
    record naming nobody that is a family move's counterpart (_family_pair, within the near
    window, the owner not having decided the two apart: `familied`) gets no edge from a
    record naming a shared payee (payee_holders) and none through its account's funding
    alone. By the owner's reasoning (2026-11-27), a row within two minutes of a same-amount
    family move is that move's other side; else a Cash ISA row of an internal move would
    also be the candidate of any same-amount shared-payee payment in the window, and neither
    would pair. Its other edges stand. The owner's decisions win: a record whose only family
    counterparts the owner ruled out keeps its shared-payee and funding edges. A record its
    source says went outside the family (§5.9) is no family move's counterpart at all."""
    same, differing = _Edges(), _Edges()
    refused: set[frozenset[UUID]] = set()
    # Two passes over the pairs rather than one list of them: their count grows with the
    # product of the records sharing an amount, and the first pass only runs for a family.
    familied = (
        {
            x.id
            for s, c in _same_amount(records, settings)
            if (s.family or c.family) and not decisions.apart(s, c)
            for x, y in ((s, c), (c, s))
            if not x.family and _family_pair(y, x, settings.near_window)
        }
        if any(x.family for x in records)
        else set[UUID]()
    )
    for s, c in _same_amount(records, settings):
        tier = registry_tier(s, c, settings.near_window)
        if tier is not None and any(_funded_only(x) and x.id in carded for x in (s, c)):
            tier = None
        if tier is None:
            tier = weak_tier(s, c)
        if tier is None or decisions.apart(s, c):
            continue
        if not (s.family or c.family) and any(
            x.id in familied and (_funded_only(x) or bool(y.payee_holders))
            for x, y in ((s, c), (c, s))
        ):
            continue
        if (tier == ONE_SIDED and not _one_sided_known(s, c, settings, known)) or (
            tier == WEAK and not _weak_known(s, c, settings, known)
        ):
            refused.add(frozenset((s.id, c.id)))
        same.add(s.id, c.id, tier)
    # Another amount: a sender naming account H meets the receivers on H naming its account.
    named: dict[tuple[UUID, UUID, UUID], list[Pairable]] = defaultdict(list)
    for x in records:
        if not x.sends and x.identified and x.holder is not None:
            named[(x.instrument_id, x.holder, x.account_id)].append(x)
    by_accounts = {key: _Timeline(found) for key, found in named.items()}
    for s in records:
        if not s.sends or not s.identified or s.holder is None:
            continue
        timeline = by_accounts.get((s.instrument_id, s.account_id, s.holder))
        for c in timeline.between(*counterpart_bounds(s, settings)) if timeline else ():
            if (
                c.quantity != -s.quantity
                and _family_allows(s, c, settings.near_window)
                and not decisions.apart(s, c)
            ):
                differing.add(s.id, c.id, MUTUAL)
    return same, differing, refused


def _decided_edges(
    records: list[Pairable], decisions: _Decisions, edges: _Edges
) -> set[frozenset[UUID]]:
    """The pairs the owner made (Decision 6 step 2), added to `edges` and returned: still
    pairs the owner could make (owner_pair_refusal: in one instrument of opposite, equal
    amounts, or two currencies differing in currency or amount whose settlement fits); the
    window does not apply. They outrank every other tier, those across currencies and of
    cards included, and the coverage gate doesn't apply to them either."""
    by_source = {x.source: x for x in records}
    decided: set[frozenset[UUID]] = set()
    for subject, other in decisions.paired:
        r, c = by_source.get(subject), by_source.get(other)
        if r is None or c is None:
            continue
        if owner_pair_refusal(r, c) is None and not decisions.apart(r, c):
            edges.add(r.id, c.id, DECIDED)
            decided.add(frozenset((r.id, c.id)))
    return decided


def _hash_edges(records: list[Pairable], decisions: _Decisions) -> _Edges:
    """The pairs hash_tier gives that no decision keeps apart: a sender meets the records of
    its chain, hash and address, whenever they were booked."""
    edges = _Edges()
    movements: dict[tuple[str, str, str], list[Pairable]] = defaultdict(list)
    for x in records:
        if x.chain is not None and x.tx_hash is not None and x.chain_address is not None:
            movements[(x.chain, x.tx_hash, x.chain_address)].append(x)
    for found in movements.values():
        for s in found:
            if not s.sends:
                continue
            for c in found:
                if hash_tier(s, c) is not None and not decisions.apart(s, c):
                    edges.add(s.id, c.id, HASH)
    return edges


def _cross_currency_edges(
    records: list[Pairable], settings: TransferSettings, decisions: _Decisions
) -> _Edges:
    """The pairs cross_currency_tier gives whose occurred_at are at most the near window
    apart (settings.near_window), and which no decision keeps apart; one naming a family
    only as the family rule allows (_family_allows: both timed too). A sender naming
    account H meets the receivers on H naming its account, sorted by time."""
    edges = _Edges()
    named: dict[tuple[UUID, UUID], list[Pairable]] = defaultdict(list)
    for x in records:
        if not x.sends and x.fiat and x.identified and x.holder is not None:
            named[(x.account_id, x.holder)].append(x)
    by_time = {
        key: sorted(found, key=lambda x: (x.occurred_at, x.id)) for key, found in named.items()
    }
    moments = {key: [x.occurred_at for x in found] for key, found in by_time.items()}
    for s in records:
        if not s.sends or not s.fiat or not s.identified or s.holder is None:
            continue
        key = (s.holder, s.account_id)
        found, times = by_time.get(key), moments.get(key)
        if found is None or times is None:
            continue
        earliest, latest = (
            s.occurred_at - settings.near_window,
            s.occurred_at + settings.near_window,
        )
        for c in found[bisect_left(times, earliest) : bisect_right(times, latest)]:
            if (
                cross_currency_tier(s, c) is not None
                and _family_allows(s, c, settings.near_window)
                and not decisions.apart(s, c)
            ):
                edges.add(s.id, c.id, MUTUAL)
    return edges


@dataclass(frozen=True)
class PairRelation:
    """The pair relation over the ledger's own records."""

    records: Mapping[UUID, Pairable]  # those that can pair at all
    rejected: frozenset[UUID]  # those of them the owner said are not a transfer
    # Every pair of the same amount, the chain's (HASH: _hash_edges) included, and every
    # pair the owner made (DECIDED, whose sides may differ: _decided_edges), both ways
    # round, with its strongest tier.
    tiers: Mapping[UUID, Mapping[UUID, Tier]]
    # A record's candidates of the same amount, or the owner's: those in the strongest tier
    # it has any in, for which that is also their own strongest (Ruling 7); a record with
    # several, outside an interchangeable group, only the one the near window gives it
    # (_several, _near_split). A record dropped so still lists the one that dropped it
    # (`partner` reads both ways).
    exact: Mapping[UUID, frozenset[UUID]]
    # The pairs of the same amount that can't be taken by themselves: the coverage gate
    # refused them (_one_sided_known, _weak_known). They are candidates all the same
    # (account type catalog design §8.3 item 3); only the owner pairs them, until an upload
    # lists their days.
    untakeable: frozenset[frozenset[UUID]]
    # A record's candidates of another amount: mutually identified ones.
    differing: Mapping[UUID, frozenset[UUID]]
    # Partners within groups of interchangeable candidates (_twins).
    twins: Mapping[UUID, UUID]
    # A record's candidates in another currency (_cross_currency_edges).
    across: Mapping[UUID, frozenset[UUID]]
    # The records whose only candidate is one in another currency, and whose only
    # candidate they are, with no candidate of the same amount either: matched with it when
    # the conversion's fee fits (`converts`, both ways round), else of another amount.
    alone_across: frozenset[UUID]
    converts: Mapping[UUID, UUID]
    # A record's candidates as a card payment or the deposit it paid (card_partners), and
    # the pairs, both ways round, of those each the other's only one, with no candidate in
    # another tier either.
    cards: Mapping[UUID, frozenset[UUID]]
    by_card: Mapping[UUID, UUID]

    def candidates(self, record_id: UUID, *, exact: bool = True) -> list[UUID]:
        """The record's candidates, of the same amount or (exact False) of another."""
        found = (self.exact if exact else self.differing).get(record_id, frozenset())
        return sorted(found)

    def takeable(self, record_id: UUID, other_id: UUID) -> bool:
        """Whether the pair may be taken automatically (not `untakeable`)."""
        return frozenset((record_id, other_id)) not in self.untakeable

    def partner(self, record_id: UUID) -> UUID | None:
        """The record's unique partner: its only candidate, whose only candidate it is, when
        the pair is takeable; or, among interchangeable candidates, the one time order
        gives it (_twins). With no candidate of the same amount, the one it converts with
        across currencies (`converts`), else the card payment or deposit it pairs with
        (`by_card`)."""
        found = self.exact.get(record_id, frozenset())
        if not found:
            across = self.converts.get(record_id)
            return across if across is not None else self.by_card.get(record_id)
        if len(found) != 1:
            return self.twins.get(record_id)
        [partner] = found
        # Its only candidate may have been narrowed to another (_near_split).
        if self.exact.get(partner, frozenset()) != frozenset({record_id}):
            return None
        return partner if self.takeable(record_id, partner) else None

    def several(self, record_id: UUID) -> bool:
        """Whether the record has candidates the rule can't choose between: any of the same
        amount, or in another currency or as a card payment's other side when it and one of
        them aren't each other's only one (several_candidates). Only a record with a
        transfer carries the reason: an unpaired card payment and its deposits have none
        (no awaiting transfer is opened for either), so for them it is the relation's word
        alone, and they stay on Unassigned for the owner to pair."""
        return bool(self.exact.get(record_id)) or self.several_beyond_exact(record_id)

    def several_beyond_exact(self, record_id: UUID) -> bool:
        """The part of several() that doesn't come from candidates of the same amount."""
        if self.across.get(record_id) and record_id not in self.alone_across:
            return True
        return bool(self.cards.get(record_id)) and record_id not in self.by_card

    def review_reason(self, record_id: UUID, *, settled: bool = False) -> ReviewReason | None:
        """Why the rule leaves a record with no partner for review: the one definition
        matching opens its transfer with and heal expects (account type catalog design §8.3
        item 3). several_candidates when it has candidates the rule can't choose between
        (several), unless all it has, but for one of another amount, is one candidate of the
        same amount it can't take by itself (`untakeable`); else amount_differs when it has
        a mutually identified one of another amount; else not_listed_in_full for that one it
        can't take, unless its transfer is `settled` before history (before_history comes
        first: the other account's history holds the transfer, so it waits for no upload);
        else none."""
        found = self.exact.get(record_id, frozenset())
        # several(), not counting a lone untakeable edge: that is only a candidate it
        # can't take by itself.
        refused = (
            len(found) == 1
            and not self.takeable(record_id, next(iter(found)))
            and not self.several_beyond_exact(record_id)
        )
        if self.several(record_id) and not refused:
            return "several_candidates"
        if self.differing.get(record_id):
            return "amount_differs"
        return "not_listed_in_full" if refused and not settled else None

    def candidate_on(self, record_id: UUID, account_id: UUID) -> bool:
        """Whether the record has a candidate of the same amount on the account: a
        placeholder there beside it would count the money twice if it is the real row
        (account type catalog design §8.3 item 3)."""
        found = self.exact.get(record_id, frozenset())
        return any(self.records[c].account_id == account_id for c in found)


def _near_split(
    records: Mapping[UUID, Pairable],
    tiers: Mapping[UUID, Mapping[UUID, Tier]],
    exact: Mapping[UUID, frozenset[UUID]],
    untakeable: Collection[frozenset[UUID]],
    near_window: timedelta,
    whole: Collection[UUID] = (),
) -> dict[UUID, frozenset[UUID]]:
    """`exact` with several candidates split by the near window (account family identifier
    design §5.10, owner's decision 2026-11-27): a record r with two or more, neither it nor
    c in `whole` (the members of interchangeable groups, _several), keeps only c,
    one of them, and c only r, when both are timed (a connector's record, or an imported
    row timed to the second), c is within `near_window` of r's instant, every other record
    in r's `tiers` (of any tier, `untakeable` included) is timed and further than
    `near_window` from it, the same holds of c's, and the pair is takeable. The owner
    moves the same amount into an account every few days, and a payment and its deposit
    are normally seconds apart, so the one nearby is the other side; a nearby candidate of
    a lower tier, or one the coverage gate refuses, still might be, and then nothing is
    split. So might an untimed candidate (a row giving only its date, stamped 00:00): its
    real time is unknown, so it can't be shown to lie outside the window, and only timed
    candidates are ruled out by time (owner's ruling, 2026-11-27). The split is for records
    that would otherwise go to review: a group that pairs as interchangeable is left whole.
    It only narrows: no record gains a candidate. A record dropped from r's or c's
    candidates still lists r or c among its own, so it pairs with neither
    (PairRelation.partner reads both ways); it was in no pair before either (it isn't in an
    interchangeable group, and r or c had several), and its candidates and review reason
    are unchanged. Whatever is left with several goes to review as before. The owner's
    decisions win: a record with a pair the owner made (DECIDED) among its candidates, or
    whose nearby candidate has one, is never split, so two of the owner's pair decisions
    for one record stay for the owner however close in time one of them is."""

    def near(r: UUID) -> set[UUID]:
        """r's candidates time doesn't rule out: untimed ones, and timed ones within the
        window. None when r itself is untimed."""
        x = records[r]
        if not x.timed:
            return set()
        return {
            c
            for c in tiers.get(r, {})
            if not records[c].timed or abs(records[c].occurred_at - x.occurred_at) <= near_window
        }

    def decided(r: UUID) -> bool:
        return DECIDED in tiers.get(r, {}).values()

    split = dict(exact)
    for r, found in exact.items():
        if len(found) < 2 or decided(r):
            continue
        nearby = near(r)
        if len(nearby) != 1:
            continue
        [c] = nearby
        if (
            c in found
            and r not in whole
            and c not in whole
            and records[c].timed
            and not decided(c)
            and near(c) == {r}
            and frozenset((r, c)) not in untakeable
        ):
            split[r], split[c] = frozenset({c}), frozenset({r})
    return split


def _twins(
    records: Mapping[UUID, Pairable],
    exact: Mapping[UUID, frozenset[UUID]],
    untakeable: Collection[frozenset[UUID]],
) -> dict[UUID, UUID]:
    """Partners for groups of interchangeable records: n records whose candidates are
    exactly the same n others, and the reverse, one side or both alike (account,
    instrument, amount, booking date: a transfer split into equal parts, or the same amount
    moved from two accounts into one, seconds apart). Owner's decision (account family
    identifier design §5.7, 2026-11-27): one alike side is enough. Any pairing of such a
    group gives the same ledger, the same transfers between the same accounts for the same
    amounts, differing only in which of identical rows each links, so a fixed order can't
    be wrong. Which links: time order, the one rule, which doesn't depend on which side
    arrived first: each side sorted by instant (a record without a real time is stamped
    00:00 on its booking date, so it sorts by that date), then by reference, the k-th of
    one linked to the k-th of the other. With real times on both sides it is time
    matching: in one dimension a sorted matching gives the least total time difference.
    (An earlier draft also asked for exactly one counterpart within the near window; the
    owner dropped it, 2026-11-27, since it never gave a link time order wouldn't.)
    Anything less alike stays for the owner's review. A side naming no account is found by
    amount and date, as a single counterpart is: an unrelated row can be among it until
    the real one arrives, and the group then no longer matches (design §5.8). A group with
    a pair that can't be taken by itself (`untakeable`) pairs none: which of its rows are
    the real ones is unknown until an upload lists their days, and a group pairs as a
    whole or not at all."""

    def alike(group: frozenset[UUID]) -> bool:
        return (
            len(
                {
                    (r.account_id, r.instrument_id, r.quantity, r.booking_date)
                    for r in (records[x] for x in group)
                }
            )
            == 1
        )

    def order(group: frozenset[UUID]) -> list[UUID]:
        return sorted(group, key=lambda x: (records[x].occurred_at, records[x].source))

    twins: dict[UUID, UUID] = {}
    checked: set[UUID] = set()
    for record_id, found in exact.items():
        if len(found) < 2 or record_id in checked:
            continue
        others = exact.get(next(iter(found)), frozenset())
        checked |= found | others  # a group is checked once, whichever member comes first
        if (
            len(others) == len(found)
            and all(exact.get(x) == others for x in found)
            and all(exact.get(x) == found for x in others)
            and (alike(found) or alike(others))
            and not any(frozenset((x, y)) in untakeable for x in found for y in others)
        ):
            for x, y in zip(order(others), order(found), strict=True):
                twins[x], twins[y] = y, x
    return twins


def _several(
    records: Mapping[UUID, Pairable],
    tiers: Mapping[UUID, Mapping[UUID, Tier]],
    exact: Mapping[UUID, frozenset[UUID]],
    untakeable: Collection[frozenset[UUID]],
    near_window: timedelta,
) -> tuple[dict[UUID, frozenset[UUID]], dict[UUID, UUID]]:
    """(exact, twins) once the rules for several candidates have applied (account family
    identifier design §5.10 and §5.7, owner's decisions 2026-11-27), in this order: the
    groups interchangeable on the candidates as found (_twins) are kept whole, to pair in
    time order; every other record is split by the near window (_near_split). The split
    is for records that would otherwise go to review, and such a group doesn't; it only
    leaves singletons, so the twins are those of the first pass."""
    twins = _twins(records, exact, untakeable)
    split = _near_split(records, tiers, exact, untakeable, near_window, twins.keys())
    return split, twins


async def pair_relation(
    session: AsyncSession,
    system: Mapping[SystemAccountKey, UUID],
    settings: TransferSettings,
    *,
    excluding: Collection[UUID] = (),
    adding: Collection[Pairable] = (),
    listing: Collection[Listing] = (),
) -> PairRelation:
    """The pair relation as the ledger stands: the single definition matching, heal and
    review all use.

    The registry pairs two records when they are on different accounts, in the same
    instrument, of opposite sign; the receiving one is booked in the sending one's window; at
    least one is identified through the registry; each identified one names the other's
    account; each other one is a bank transfer, or names nobody on an account funded by bank
    transfer (_may_be_transfer) and no card payment could have paid it (card evidence comes
    first); and neither is rejected nor decided never to pair with the other. A record naming
    a bank account several own accounts hold counts as identified to that set: it pairs so
    with a record on one of them that identifies no account (_names_held). Where the
    registry doesn't pair two records, a sort code alone may, as the weakest tier
    (weak_tier). A record naming an account family pairs by the family rule alone (account
    family identifier design §5.3, owner's decision 2026-11-27): with a record on an account
    it names that names the family back, or with one there naming nobody when both are
    timed and their instants at most the near window apart; and a record naming nobody that
    is such a move's counterpart gets no edge from a shared payee's record or through its
    account's funding alone (family evidence comes first). Two records in different
    currencies pair when
    cross_currency_tier takes them, within the near window, each the other's only such
    candidate and neither with one of the same amount; their conversion's fee must fit
    (conversion_postings), else they are for review as of another amount. A card payment
    and a deposit on one of its merchant's holder accounts pair when card_tier takes them,
    each the other's only such candidate and neither with a candidate in another tier
    (card_partners). Two on-chain movements of one transaction, address and amount pair
    when hash_tier takes them, whenever they were booked, above every tier but the owner's
    (Bitcoin wallet design §5.8). The owner pairs two records with a pair decision. A pair
    of the same amount the coverage gate refuses (design §5.8) is a candidate like any
    other, one that can't be taken by itself (`untakeable`), unless the owner or the chain's
    hash pairs it.

    Where a record has several candidates of the same amount, two rules follow (account
    family identifier design §5.10 and §5.7, owner's decisions 2026-11-27; _several),
    after the one above of whether two records may pair at all. A group of interchangeable
    records, one side of which (or both) is alike, pairs in time order and stays whole
    (_twins). Every other record pairs with the one candidate that is, both timed, each
    the other's only candidate of any tier time doesn't rule out, within the near window,
    when that pair is takeable (_near_split); an untimed candidate is never ruled out, its
    real time being unknown. Whatever is left with several is for review.

    `excluding` leaves records out as if they were gone (a row about to be deleted);
    `adding` puts records in as if they were posted (a row being staged), decisions about
    their references included; `listing`, the days their import would list in full."""
    decisions = await _load_decisions(session)
    records = await _load_records(session, system, decisions, excluding) + list(adding)
    # The records a card payment could have paid (and the payments), whatever else pairs.
    carded, _ = card_partners(records, settings.near_window, decisions.apart, ())
    same, differing, refused = _registry_edges(
        records, settings, decisions, await _load_known(session, listing), carded=carded.keys()
    )
    decided = _decided_edges(records, decisions, same)
    hashed = _hash_edges(records, decisions)
    for r, found in hashed.tiers.items():
        for c in found:
            same.add(r, c, HASH)
    # The coverage gate is for a counterpart found by amount and date: a pair the owner
    # made, or the chain's hash gives, is no such guess.
    untakeable = frozenset(
        refused - decided - {frozenset((r, c)) for r, found in hashed.tiers.items() for c in found}
    )
    best = {r: min(found.values()) for r, found in same.tiers.items()}
    exact = {
        r: frozenset(c for c, tier in found.items() if tier == best[r] == best[c])
        for r, found in same.tiers.items()
    }
    exact = {r: found for r, found in exact.items() if found}
    by_id = {x.id: x for x in records}
    exact, twins = _several(by_id, same.tiers, exact, untakeable, settings.near_window)
    across = {
        r: frozenset(found)
        for r, found in _cross_currency_edges(records, settings, decisions).tiers.items()
    }
    alone: set[UUID] = set()
    converts: dict[UUID, UUID] = {}
    # A neighbour already paired in its own currency (in `exact`) still counts as a
    # candidate across: the record then has several, and is left for review rather than
    # paired around the neighbour, which is the safe side.
    for r, found in across.items():
        if len(found) != 1 or r in exact:
            continue
        [c] = found
        if across.get(c) != frozenset({r}) or c in exact:
            continue
        alone.add(r)
        s, other = (by_id[r], by_id[c]) if by_id[r].sends else (by_id[c], by_id[r])
        fits, _ = _conversion_fee(
            (s.instrument_id, -s.quantity),
            (other.instrument_id, other.quantity),
            leg_fees(s, other),
        )
        if not fits:
            differing.add(r, c, MUTUAL)  # for review, as a counterpart of another amount
        else:
            converts[r] = c
    # As across: a record any other tier gives a candidate never pairs as a card's, and a
    # card candidate that has one leaves the record for the owner.
    cards, by_card = card_partners(
        records, settings.near_window, decisions.apart, exact.keys() | across.keys()
    )
    return PairRelation(
        records={x.id: x for x in records},
        rejected=frozenset(x.id for x in records if x.source in decisions.rejected),
        tiers={r: dict(found) for r, found in same.tiers.items()},
        exact=exact,
        untakeable=untakeable,
        differing={r: frozenset(found) for r, found in differing.tiers.items()},
        twins=twins,
        across=across,
        alone_across=frozenset(alone),
        converts=converts,
        cards=cards,
        by_card=by_card,
    )
