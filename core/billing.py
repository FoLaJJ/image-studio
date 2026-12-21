"""Store rates as integer millionths of a currency unit."""
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .capabilities import capabilities

CURRENCIES = {'USD', 'CNY'}
SCALE = 1_000_000


def rate(value):
    try:
        price = Decimal(value or '0')
        if not price.is_finite() or not 0 <= price <= 100_000:
            raise ValueError()
        return int((price * SCALE).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        raise ValueError('价格须介于 0 和 100000 之间') from None


def charge(channel, usage, images=1, calls=1, size='auto'):
    channel = dict(channel)
    kind = channel['billing']
    if kind == 'image':
        tier = size_tier(channel, size)
        if size == 'auto':
            tier = channel.get('default_tier', '')
        rates = json.loads(channel.get('resolution_rates') or '{}')
        return rates.get(tier, channel.get('image_rate', 0)) * images
    if kind == 'call':
        return channel['call_rate'] * calls
    if kind != 'tokens':
        return None
    total = 0
    output = usage.get('output')
    if channel['output_rate'] and output is None:
        return None
    total += (output or 0) * channel['output_rate']

    input_total = usage.get('input')
    cached = usage.get('cached_input')
    image_input = usage.get('image_input')
    cached_rate = channel.get('cached_input_rate')
    image_rate = channel.get('image_input_rate')
    if cached_rate is not None and cached is None:
        return None
    if image_rate is not None and image_input is None:
        return None
    if input_total is None and channel['input_rate']:
        return None

    regular_input = input_total or 0
    discounted = 0
    if cached_rate is not None:
        regular_input = max(0, regular_input - cached)
        discounted += cached * (channel['input_rate'] - cached_rate)
    if image_rate is not None:
        regular_input = max(0, regular_input - image_input)
        discounted += image_input * (channel['input_rate'] - image_rate)
    total += regular_input * channel['input_rate'] - discounted
    return total // SCALE


def size_tier(channel, size):
    if size == 'auto':
        return ''
    if '@' in size:
        return size.partition('@')[0]
    for tier, values in capabilities(channel)['sizes'].items():
        if size in values.values():
            return tier
    return ''


def money(value):
    return '—' if value is None else f'{Decimal(value) / SCALE:.6f}'.rstrip('0').rstrip('.')
