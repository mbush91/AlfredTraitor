"""Independent local estimated generation budget; never a provider billing cap."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext


class BudgetExceeded(RuntimeError):
    """No further generation may be reserved at the configured daily limit."""


def _units(amount, rounding):
    # Integer nanodollars avoid floating point or SQLite decimal coercion.
    # Bound all values well below the signed 64-bit SQLite integer limit.
    if not isinstance(amount, Decimal) or not amount.is_finite() or not 0 <= amount <= 10_000_000:
        raise ValueError("Invalid budget amount")
    with localcontext() as context:
        context.prec = 40
        return int((amount * 1_000_000_000).to_integral_value(rounding=rounding))


class DailyBudget:
    def __init__(self, connection, limit, now=lambda: datetime.now(timezone.utc)):
        self.db = connection
        self.limit = _units(limit, ROUND_FLOOR)
        if self.limit < 1:
            raise ValueError("Daily budget too small")
        self.now = now
        if self.db.in_transaction:
            raise ValueError("Budget requires an independent transaction")
        # The reservation must commit durably before the provider call.
        self.db.execute("PRAGMA synchronous=FULL")
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS ai_generation_budget (
                reservation_id INTEGER PRIMARY KEY,
                utc_day TEXT NOT NULL,
                amount_nusd INTEGER NOT NULL CHECK(typeof(amount_nusd)='integer' AND amount_nusd >= 0),
                settled INTEGER NOT NULL CHECK(settled IN (0,1))
            )""")
            self.db.execute("""CREATE INDEX IF NOT EXISTS ai_generation_budget_day
                ON ai_generation_budget(utc_day)""")

    def reserve(self, maximum_cost):
        amount = _units(maximum_cost, ROUND_CEILING)
        if amount < 1:
            raise ValueError("Reservation must be positive")
        now = self.now()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("Budget clock must be timezone aware")
        day = now.astimezone(timezone.utc).date().isoformat()
        if self.db.in_transaction:
            raise ValueError("Budget requires an independent transaction")
        # BEGIN IMMEDIATE serializes the check and insertion across connections.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            latest = self.db.execute("SELECT MAX(utc_day) FROM ai_generation_budget").fetchone()[0]
            if latest is not None and day < latest:
                raise BudgetExceeded("Budget clock moved backwards")
            used = self.db.execute(
                "SELECT COALESCE(SUM(amount_nusd),0) FROM ai_generation_budget WHERE utc_day=?",
                (day,)).fetchone()[0]
            if type(used) is not int or used < 0 or used + amount > self.limit:
                raise BudgetExceeded("Daily model budget exhausted")
            cursor = self.db.execute(
                "INSERT INTO ai_generation_budget(utc_day,amount_nusd,settled) VALUES (?,?,0)",
                (day, amount))
            return cursor.lastrowid

    def settle(self, reservation_id, actual_cost):
        amount = _units(actual_cost, ROUND_CEILING)
        if type(reservation_id) is not int or reservation_id < 1 or self.db.in_transaction:
            raise ValueError("Invalid settlement")
        # Settlement only ever reduces one existing reservation once. Its
        # original UTC day is unchanged even when a request crosses midnight.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            cursor = self.db.execute(
                """UPDATE ai_generation_budget SET amount_nusd=?,settled=1
                   WHERE reservation_id=? AND settled=0 AND amount_nusd>=?""",
                (amount, reservation_id, amount))
            if cursor.rowcount != 1:
                raise ValueError("Invalid or already settled reservation")


def budget_status(db, *, observed, now, daily_limit=None):
    """Read aggregates in the caller's consistent read-only transaction."""
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("Budget clock must be timezone aware")
    day = now.astimezone(timezone.utc).date().isoformat()
    limit = None if daily_limit is None else _units(daily_limit, ROUND_FLOOR)
    if limit is not None and limit < 1:
        raise ValueError("Daily budget too small")

    def usd(units):
        # Exact decimal strings, including fractional cents; no JSON floats.
        return None if units is None else format(Decimal(units).scaleb(-9), ".9f")

    report = {
        "status": "not_observed", "utc_day": day, "limit_usd": usd(limit),
        "settled_usd": None, "unsettled_usd": None, "accounted_usd": None,
        "remaining_usd": None, "cap_reached": None,
        "unsettled_today": None, "unsettled_prior_days": None,
        "clock_rollback_detected": None, "provider_billing_verified": False,
    }
    if not observed:
        return report

    # Fail closed on malformed evidence instead of silently excluding rows.
    if db.execute("""SELECT 1 FROM ai_generation_budget
        WHERE typeof(utc_day) != 'text'
           OR strftime('%Y-%m-%d',utc_day,'+0 days') IS NOT utc_day
           OR typeof(amount_nusd) != 'integer' OR amount_nusd < 0
           OR amount_nusd > 10000000000000000
           OR typeof(settled) != 'integer' OR settled NOT IN (0,1)
           OR (settled=0 AND amount_nusd=0)
        LIMIT 1""").fetchone() is not None:
        raise ValueError("Invalid budget evidence")

    settled, unsettled, count = db.execute("""SELECT
        COALESCE(SUM(CASE WHEN settled=1 THEN amount_nusd ELSE 0 END),0),
        COALESCE(SUM(CASE WHEN settled=0 THEN amount_nusd ELSE 0 END),0),
        COUNT(CASE WHEN settled=0 THEN 1 END)
        FROM ai_generation_budget WHERE utc_day=?""", (day,)).fetchone()
    prior = db.execute("""SELECT COUNT(*) FROM ai_generation_budget
        WHERE utc_day<? AND settled=0""", (day,)).fetchone()[0]
    future = db.execute("""SELECT 1 FROM ai_generation_budget
        WHERE utc_day>? LIMIT 1""", (day,)).fetchone() is not None
    total = settled + unsettled
    comparable = limit is not None and not future
    report.update(
        status="observed", settled_usd=usd(settled), unsettled_usd=usd(unsettled),
        accounted_usd=usd(total),
        remaining_usd=usd(max(0, limit-total)) if comparable else None,
        cap_reached=total >= limit if comparable else None,
        unsettled_today=count, unsettled_prior_days=prior,
        clock_rollback_detected=future,
    )
    return report
