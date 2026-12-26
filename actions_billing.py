"""Local Actions account totals. Missing or incomplete days have no dollar value."""
import datetime
import json
import math
import re
import actions_projects
from outcome_delivery import GitHub, Gap

DAY = 86400


def read(api, kind, name, date):
    if kind not in ("organizations", "users") or not re.fullmatch(r"[A-Za-z0-9-]+", name):
        raise ValueError("invalid billing account")
    path = (f"{kind}/{name}/settings/billing/usage/summary?year={date.year}&month={date.month}"
            f"&day={date.day}&product=actions")
    data = api.get(path)["usageItems"]
    rows = [r for r in data if r["product"].lower() == "actions"]
    if not rows:
        raise ValueError("no Actions data")
    def total(key, unit=None):
        values = [r[key] for r in rows if not unit or r["unitType"] == unit]
        if not all(type(v) in (int, float) and math.isfinite(v) for v in values):
            raise ValueError("invalid amount")
        return round(sum(values), 8)
    return dict(minutes=total("grossQuantity", "minutes"), gross_usd=total("grossAmount"),
                discounts_usd=total("discountAmount"), net_usd=total("netAmount"))


def collect(state, folder, until):
    file = folder / "billing-sources.json"
    if not file.exists():
        return []
    try:
        config = json.loads(file.read_bytes())
        accounts = [(kind, name) for kind, names in config.items() for name in names
                    if isinstance(names, list) and isinstance(name, str)]
    except (OSError, ValueError, TypeError, AttributeError):
        return ["Actions billing configuration unreadable"]
    api = GitHub()
    gaps = []
    for kind, name in accounts:
        ledger = state.setdefault("billing", {}).setdefault(name, {})
        for start in range(state["anchor"], until // DAY * DAY, DAY):
            date = datetime.datetime.fromtimestamp(start, datetime.timezone.utc).date()
            key = str(start)
            if key in ledger and "projects" in ledger[key] and start < until - 14*DAY:
                continue
            try:
                totals = read(api, kind, name, date)
                ledger[key] = totals
                try:
                    totals["projects"] = actions_projects.breakdown(api, f"{kind}/{name}", start, totals)
                except actions_projects.ERRORS:
                    gaps.append(f"{name} · Actions repository billing incomplete for {date}")
            except (OSError, Gap, ValueError, KeyError, TypeError, AttributeError):
                gaps.append(f"{name} · Actions billing refresh incomplete")
                break
    return gaps


def weeks(state):
    for start in range(state["anchor"], state["until"], 7*DAY):
        for name, ledger in sorted(state.get("billing", {}).items()):
            days = [ledger[str(t)] for t in range(start, start + 7*DAY, DAY) if str(t) in ledger]
            row = dict(start=datetime.datetime.fromtimestamp(start, datetime.timezone.utc).date().isoformat(),
                       account=name, days=len(days))
            for key in ("minutes", "gross_usd", "discounts_usd", "net_usd"):
                row[key] = round(sum(d[key] for d in days), 6) if len(days) == 7 else None
            yield row
