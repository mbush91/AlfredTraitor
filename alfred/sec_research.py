"""Bounded, read-only public SEC EDGAR filing discovery."""
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import re
import time
from urllib.request import Request, build_opener, HTTPRedirectHandler


_TICKERS = "https://www.sec.gov/files/company_tickers.json"
_SUBMISSIONS = "https://data.sec.gov/submissions/CIK"
_FORMS = frozenset(form + suffix for form in ("10-K", "10-Q", "8-K", "20-F", "6-K")
                   for suffix in ("", "/A"))
_MAX_BYTES = 8 * 1024 * 1024
# Exact standard concepts only. Never silently substitute a different accounting metric.
_DURATION = {
    "RevenueFromContractWithCustomerExcludingAssessedTax": "USD",
    "Revenues": "USD", "SalesRevenueNet": "USD", "NetIncomeLoss": "USD",
    "OperatingIncomeLoss": "USD", "GrossProfit": "USD",
    "EarningsPerShareDiluted": "USD/shares",
    "NetCashProvidedByUsedInOperatingActivities": "USD",
    "NetCashProvidedByUsedInInvestingActivities": "USD",
    "NetCashProvidedByUsedInFinancingActivities": "USD",
    "PaymentsToAcquirePropertyPlantAndEquipment": "USD",
}
_INSTANT = {
    "Assets": "USD", "Liabilities": "USD", "StockholdersEquity": "USD",
    "CashAndCashEquivalentsAtCarryingValue": "USD", "LongTermDebtCurrent": "USD",
    "LongTermDebtNoncurrent": "USD", "LongTermDebt": "USD", "ShortTermBorrowings": "USD",
}
_FACT_FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A"}
_CONCEPT_URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK"


class SecError(ValueError):
    """Sanitized research failure."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get_json(url, headers):
    with build_opener(_NoRedirect()).open(Request(url, headers=headers), timeout=10) as response:
        body = response.read(_MAX_BYTES + 1)
    if len(body) > _MAX_BYTES:
        raise SecError("SEC response exceeds size limit")
    return json.loads(body)


def _now():
    return datetime.now(timezone.utc)


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise SecError("Invalid SEC date")
    return date.fromisoformat(value)


class SecResearch:
    def __init__(self, user_agent, transport=_get_json, now=_now):
        if (not isinstance(user_agent, str) or not 5 <= len(user_agent) <= 200
                or not all(32 <= ord(c) < 127 for c in user_agent)
                or not re.fullmatch(r".+ [^ @]+@[^ @]+\.[^ @]+", user_agent)):
            raise ValueError("SEC_USER_AGENT requires application name and contact email")
        self._headers = {"User-Agent": user_agent, "Accept": "application/json"}
        self._transport, self._now = transport, now
        self._last_request = None

    def _get(self, url):
        if self._last_request is not None:
            time.sleep(max(0, 0.25 - (time.monotonic() - self._last_request)))
        self._last_request = time.monotonic()
        value = self._transport(url, dict(self._headers))
        if not isinstance(value, dict):
            raise SecError("Invalid SEC response")
        return value

    def _resolve_cik(self, symbol):
        mapping = self._get(_TICKERS)
        if len(mapping) > 100000:
            raise SecError("SEC ticker map exceeds limit")
        # SEC uses hyphens for some share classes (e.g. BRK-B).
        ticker = symbol.replace(".", "-")
        matches = [row["cik_str"] for row in mapping.values()
                   if isinstance(row, dict) and row.get("ticker") == ticker]
        if len(matches) != 1 or type(matches[0]) is not int or not 1 <= matches[0] <= 9999999999:
            raise SecError("SEC ticker not uniquely mapped")
        return str(matches[0]).zfill(10)

    def recent_filings(self, symbol, limit):
        if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", symbol)
                or type(limit) is not int or not 1 <= limit <= 8):
            raise SecError("Invalid SEC filing request")
        try:
            cik = self._resolve_cik(symbol)
            ticker = symbol.replace(".", "-")
            source_url = _SUBMISSIONS + cik + ".json"
            data = self._get(source_url)
            if str(data["cik"]).zfill(10) != cik or not isinstance(data["tickers"], list) or ticker not in data["tickers"]:
                raise SecError("SEC issuer mismatch")
            recent = data["filings"]["recent"]
            fields = ("form", "filingDate", "reportDate", "acceptanceDateTime",
                      "accessionNumber", "primaryDocument")
            columns = [recent[key] for key in fields]
            if not all(isinstance(col, list) and len(col) == len(columns[0]) <= 20000
                       for col in columns):
                raise SecError("Invalid SEC filing columns")
            now = self._now()
            if now.tzinfo is None:
                raise SecError("Missing retrieval timezone")
            rows = []
            seen = set()
            for form, filed, report, accepted, accession, document in zip(*columns):
                if not isinstance(form, str):
                    raise SecError("Invalid SEC form")
                if form not in _FORMS:
                    continue
                filing_date = _date(filed)
                if report != "":
                    _date(report)
                if not isinstance(accepted, str) or len(accepted) > 40:
                    raise SecError("Invalid SEC acceptance time")
                stamp = datetime.fromisoformat(accepted.replace("Z", "+00:00"))
                if stamp.tzinfo is None or stamp > now or filing_date > now.date():
                    raise SecError("Future or ambiguous SEC timestamp")
                if (not isinstance(accession, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)
                        or accession in seen or not isinstance(document, str)
                        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", document)
                        or ".." in document):
                    raise SecError("Invalid SEC filing identifier")
                seen.add(accession)
                url = ("https://www.sec.gov/Archives/edgar/data/" + str(int(cik)) + "/"
                       + accession.replace("-", "") + "/" + document)
                rows.append((stamp, {"form": form, "filing_date": filed, "report_date": report or None,
                                     "accepted_at": accepted, "accession_number": accession, "url": url}))
            rows.sort(key=lambda row: (row[0], row[1]["accession_number"]), reverse=True)
            return {"source": "sec_edgar", "source_url": source_url, "symbol": symbol,
                    "cik": cik, "retrieved_at": now.isoformat(),
                    "truncated": len(rows) > limit, "coverage": "recent_submissions_only",
                    "filings": [row[1] for row in rows[:limit]]}
        except Exception:
            raise SecError("SEC filing discovery unavailable or invalid") from None

    def financial_facts(self, symbol, concept, period, limit):
        """Return exact as-filed facts for one concept and comparable duration."""
        if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", symbol)
                or not isinstance(concept, str) or not isinstance(period, str)
                or not ((concept in _DURATION and period in ("quarter", "annual"))
                        or (concept in _INSTANT and period == "instant"))
                or type(limit) is not int or not 1 <= limit <= 4):
            raise SecError("Invalid SEC financial fact request")
        try:
            cik = self._resolve_cik(symbol)
            unit = (_INSTANT if period == "instant" else _DURATION)[concept]
            url = _CONCEPT_URL + cik + "/us-gaap/" + concept + ".json"
            data = self._get(url)
            if (str(data["cik"]).zfill(10) != cik or data["taxonomy"] != "us-gaap"
                    or data["tag"] != concept or not isinstance(data["units"], dict)):
                raise SecError("SEC concept mismatch")
            raw = data["units"].get(unit, [])
            if not isinstance(raw, list) or len(raw) > 20000:
                raise SecError("Invalid SEC fact list")
            now = self._now()
            if now.tzinfo is None:
                raise SecError("Missing retrieval timezone")
            # SEC facts supply filing dates, not acceptance times. Conservatively
            # exclude the entire current US Eastern day, rather than assuming midnight availability.
            from zoneinfo import ZoneInfo
            cutoff = now.astimezone(ZoneInfo("America/New_York")).date()
            versions = {}
            for fact in raw:
                if not isinstance(fact, dict):
                    raise SecError("Invalid SEC fact")
                if fact.get("form") not in _FACT_FORMS:
                    continue
                filed, end = _date(fact["filed"]), _date(fact["end"])
                if end > filed:
                    raise SecError("Invalid SEC reporting dates")
                if filed >= cutoff:
                    continue
                start = fact.get("start")
                if period == "instant":
                    if start is not None:
                        continue
                else:
                    if start is None:
                        continue
                    days = (end - _date(start)).days + 1
                    if days <= 0:
                        raise SecError("Invalid SEC reporting interval")
                    low, high = (61, 121) if period == "quarter" else (335, 395)
                    if not low <= days <= high:
                        continue
                accession = fact["accn"]
                value = fact["val"]
                if (not isinstance(accession, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)
                        or type(value) not in (int, float)):
                    raise SecError("Invalid SEC fact value or accession")
                number = Decimal(str(value))
                if not number.is_finite() or abs(number) > Decimal("1e18"):
                    raise SecError("Invalid SEC fact magnitude")
                key = (start, fact["end"], fact["filed"])
                row = {"start": start, "end": fact["end"], "filed": fact["filed"],
                       "value": str(number), "form": fact["form"],
                       "accession_number": accession}
                previous = versions.get(key)
                if previous is not None:
                    if Decimal(previous["value"]) != number:
                        raise SecError("Conflicting facts for same period and filing date")
                    if previous["accession_number"] >= accession:
                        continue
                versions[key] = row
            latest = {}
            for (start, end, filed), row in versions.items():
                key = (start, end)
                if key not in latest or filed > latest[key]["filed"]:
                    latest[key] = row
            rows = sorted(latest.values(), key=lambda row: (row["end"], row["start"] or ""), reverse=True)
            return {"source": "sec_edgar", "source_url": url, "symbol": symbol,
                    "cik": cik, "taxonomy": "us-gaap", "concept": concept, "unit": unit,
                    "period": period, "retrieved_at": now.isoformat(),
                    "filed_before": cutoff.isoformat(), "truncated": len(rows) > limit,
                    "facts": rows[:limit]}
        except Exception:
            raise SecError("SEC financial facts unavailable or invalid") from None
