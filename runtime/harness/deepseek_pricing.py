"""Pinned USD tariff for the standalone DeepSeek Flash CLI route."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext


PRICE_SOURCE = 'DeepSeek-V4.1-Flash-1017 USD peak/off-peak 2026-11-24'
# Per token, in order: cache hit, cache miss, output.
PEAK = tuple(map(Decimal, ('0.000000006', '0.0000003', '0.0000012')))
BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class DeepSeekFlashPricing:
    ordinary_days: frozenset[date]
    holidays: frozenset[date]

    @classmethod
    def from_settings(cls, settings):
        days = settings.get('CANARY_DEEPSEEK_CHINA_DAY_TYPES')
        if not isinstance(days, dict):
            raise ValueError('explicit DeepSeek pricing calendar required')
        ordinary, holidays = set(), set()
        for key, value in days.items():
            day = date.fromisoformat(key)
            if day.isoformat() != key or value not in ('ordinary', 'holiday'):
                raise ValueError('invalid DeepSeek pricing calendar')
            (holidays if value == 'holiday' else ordinary).add(day)
        return cls(frozenset(ordinary), frozenset(holidays))

    def peak_at(self, stamp):
        if stamp.weekday() >= 5 or not (1 <= stamp.hour < 4 or 6 <= stamp.hour < 10):
            return False
        day = stamp.astimezone(BEIJING).date()
        if day in self.holidays:
            return False
        return True if day in self.ordinary_days else None

    def settle(self, data, sent, received, starts_at, expires_at, max_input, max_output):
        # `created` is completion creation time. Only price a request whose
        # entire observed window has one known tier; never choose a tier from
        # the creation timestamp or settlement clock alone.
        created = data.get('created')
        if not starts_at <= sent <= received < expires_at:
            return None, 'pricing_window_outside_authorization'
        if created is None:
            return None, 'response_created_missing'
        if type(created) is not int:
            return None, 'response_created_invalid'
        # A provider second is [t, t+1s); use its last included microsecond so
        # an expiry or tariff change exactly at t+1s stays outside that second.
        try:
            first = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=created)
        except OverflowError:
            return None, 'response_created_outside_request'
        last = first.replace(microsecond=999999)
        if first < starts_at or last >= expires_at:
            return None, 'response_created_outside_request'
        start, end = min(first, sent), max(last, received)
        peak = self.peak_at(start)
        if peak is None:
            return None, 'tariff_day_type_unknown'
        boundary = start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        while boundary <= end:
            tier = self.peak_at(boundary)
            if tier is None:
                return None, 'tariff_day_type_unknown'
            if tier is not peak:
                return None, 'tariff_changed_during_request'
            boundary += timedelta(hours=1)

        usage = data.get('usage')
        fields = ('prompt_cache_hit_tokens', 'prompt_cache_miss_tokens', 'completion_tokens',
                  'prompt_tokens', 'total_tokens')
        if usage is None:
            return None, 'usage_missing'
        if not isinstance(usage, dict):
            return None, 'usage_not_object'
        for key in fields:
            if key not in usage:
                return None, f'usage_counter_missing_{key}'
        if not usage.keys() <= set(fields) | {'prompt_tokens_details', 'completion_tokens_details'}:
            return None, 'usage_unrecognized_field'
        for key in fields:
            if type(usage[key]) is not int or usage[key] < 0:
                return None, f'usage_counter_invalid_{key}'
        hit, miss, output, prompt, total = (usage[k] for k in fields)
        if hit + miss != prompt:
            return None, 'usage_cache_sum_mismatch'
        if prompt + output != total:
            return None, 'usage_total_mismatch'
        if prompt > max_input:
            return None, 'usage_input_limit_exceeded'
        if output > max_output:
            return None, 'usage_output_limit_exceeded'
        if 'prompt_tokens_details' in usage:
            detail = usage['prompt_tokens_details']
            if (not isinstance(detail, dict) or detail.keys() != {'cached_tokens'}
                    or type(detail['cached_tokens']) is not int or detail['cached_tokens'] != hit):
                return None, 'usage_prompt_details_invalid'
        if 'completion_tokens_details' in usage:
            detail = usage['completion_tokens_details']
            if (not isinstance(detail, dict) or detail.keys() != {'reasoning_tokens'}
                    or type(detail['reasoning_tokens']) is not int or not 0 <= detail['reasoning_tokens'] <= output):
                return None, 'usage_completion_details_invalid'
        with localcontext() as ctx:
            ctx.prec = 80
            cost = sum(rate * count for rate, count in zip(PEAK, (hit, miss, output))) / (1 if peak else 2)
            return cost, None


def utc_now():
    return datetime.now(timezone.utc)
