"""Reuse a verified same-target macro response during closely spaced scheduled index checks."""

import hashlib
import json
import re
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from .market_clock import calendar
from .pipeline import digest


class MacroDelivery:
    timezone = ZoneInfo('Asia/Shanghai')

    def __init__(self, cache, target, *, scheduled):
        self.target = target
        self.folder = Path(cache)
        self.pointer = self.folder / 'macro-delivery' / (target + '.json')
        self.previous = {}
        if scheduled and self.pointer.is_file():
            try:
                ref = json.loads(self.pointer.read_bytes())
                if re.fullmatch(r'macro-[a-f0-9]{64}\.json', ref['name']):
                    raw = (self.folder / ref['name']).read_bytes()
                    if hashlib.sha256(raw).hexdigest() == ref['sha256']:
                        saved = json.loads(raw)
                        if saved['target'] == target and ref['name'] == 'macro-' + digest(saved) + '.json':
                            self.previous = saved
            except (OSError, ValueError, TypeError, KeyError):
                # Corrupt or missing cache cannot authorize reuse; the primary is still queried.
                self.previous = {}
        self.receipts = {}

    @staticmethod
    def expected_ppi(events, target, now):
        local = now.astimezone(MacroDelivery.timezone)
        visible_to = min(local.date().isoformat(), target)
        months = []
        for month, event in events.items():
            day = event.get('actual_ppi_date') or event['scheduled_ppi']
            if day < visible_to or (day == visible_to and
                                    (day < local.date().isoformat() or local.time() >= time(9, 30))):
                months.append(month)
        if not months:
            raise ValueError('PPI发布依据缺失')
        last_scheduled = max(event['scheduled_ppi'] for event in events.values())
        if visible_to[:7] > last_scheduled[:7]:
            return None  # The pinned official calendar no longer covers this month.
        return max(months)

    def get(self, name, endpoint, parameters, expected, fetch, *, clock=lambda: datetime.now(UTC)):
        now = clock()
        prior = self.previous.get('macro_receipts', {}).get(name, {})
        rows = self.previous.get(name)
        stamp = prior.get('received_at')
        if (rows and stamp and prior.get('endpoint') == endpoint and prior.get('parameters') == parameters
                and prior.get('expected') == expected):
            received = datetime.fromisoformat(stamp)
            # A receipt obtained before China's 17:30 bond-curve window must be rechecked after it.
            window = datetime.combine(datetime.fromisoformat(self.target).date(), time(17, 30), self.timezone)
            crossed_window = name != 'ppi' and received < window <= now
            wait = timedelta(hours=6) if expected and prior['latest'] >= expected else timedelta(hours=1)
            if not crossed_window and timedelta(0) <= now - received < wait:
                self.receipts[name] = {**prior, 'acquisition': 'reused', 'expected': expected}
                return rows
        rows = fetch(endpoint, parameters)
        completed = clock()
        dates = []
        for row in rows:
            if name == 'ppi':
                day = datetime.fromisoformat(row['date'])
                if day.tzinfo is not None:
                    day = day.astimezone(self.timezone)
                dates.append(day.date().isoformat())
            else:
                dates.append(date.fromisoformat(row['date'][:10]).isoformat())
        latest = max((day for day in dates if day <= self.target), default='')
        self.receipts[name] = dict(endpoint=endpoint, parameters=parameters,
                                   received_at=completed.isoformat(), acquisition='fetched',
                                   expected=expected, latest=latest[:7] if name == 'ppi' else latest)
        return rows

    def rate_status(self, name):
        receipt = self.receipts[name]
        latest = receipt['latest']
        received = datetime.fromisoformat(receipt['received_at'])
        due = datetime.combine(datetime.fromisoformat(self.target).date(), time(17, 30), self.timezone)
        previous = calendar('CN').previous_session(self.target).date().isoformat()
        pending_publication = received < due and latest >= previous
        status = 'current' if latest == self.target else 'waiting_release' if pending_publication else 'pending'
        return dict(collection_status=status, latest_date=latest, expected_date=self.target,
                    upstream_window=due.isoformat(), received_at=received.isoformat())

    def can_reuse_inputs(self, rates, gov, released, *, scoring_model=None):
        from . import dividend_quality_model
        model = scoring_model or dividend_quality_model

        # Do not defer a new primary request while an adopted input is missing or expired.
        cd = {r['date'][:10]: r['cdnaaa_y1'] for r in rates}
        treasury = {r['date'][:10]: r['tcm_y1'] for r in gov}
        paired = [{'date': day, 'value': cd[day] - treasury[day]}
                  for day in sorted(cd.keys() & treasury.keys()) if day <= self.target
                  and cd[day] is not None and treasury[day] is not None]
        for key, rows in [('ppi', released), ('cd1y', paired)]:
            if not rows:
                return False
            try:
                used = model.raw_usage({'object': model.SERIES[key][0], 'observations': rows}, self.target)
            except (IndexError, ValueError, KeyError):
                return False
            if not used['source_date'] or (key == 'cd1y' and used['carry_sessions'] != 0):
                return False
        return True

    def remember(self, path, sha):
        self.pointer.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.pointer.with_suffix('.' + uuid4().hex + '.pending')
        try:
            temporary.write_text(json.dumps(dict(name=path.name, sha256=sha)) + '\n')
            temporary.replace(self.pointer)
        finally:
            temporary.unlink(missing_ok=True)
