"""Price and measure each turn before aggregating by day and model."""

import math

FIELDS = ('input', 'output', 'cacheRead', 'cacheWrite')


def amount(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def accumulate(groups, model, usage):
    cost = usage.get('cost')
    if not isinstance(cost, dict) or not all(amount(cost.get(k)) for k in (*FIELDS, 'total')):
        return
    if not math.isclose(sum(cost[k] for k in FIELDS), cost['total'], abs_tol=1e-7):
        return
    if model not in groups:
        groups[model] = dict(turns=0, measured=0, priced=0, savings=0.0,
                             tokens=dict.fromkeys(FIELDS, 0), cost=dict.fromkeys(FIELDS, 0.0))
    row = groups[model]
    row['turns'] += 1
    for k in FIELDS:
        row['cost'][k] += cost[k]
    if not all(type(usage.get(k)) is int and usage[k] >= 0 for k in FIELDS):
        return
    if sum(usage[k] for k in FIELDS) != usage.get('totalTokens'):
        return
    row['measured'] += 1
    for k in FIELDS:
        row['tokens'][k] += usage[k]
    cached = usage['cacheRead'] + usage['cacheWrite']
    if cached and usage['input'] and cost['input'] and all(
            not usage[k] or cost[k] for k in ('cacheRead', 'cacheWrite')):
        row['priced'] += 1
        row['savings'] += cached * cost['input'] / usage['input'] - cost['cacheRead'] - cost['cacheWrite']


def validate_components(groups, total, tokens, models):
    if not isinstance(groups, dict):
        raise ValueError('invalid components')
    cost_sum = token_sum = 0
    for model, row in groups.items():
        if model not in models or not isinstance(row, dict) or set(row) != {'turns', 'measured', 'priced', 'savings', 'tokens', 'cost'}:
            raise ValueError('invalid model breakdown')
        if not all(type(row[k]) is int for k in ('turns', 'measured', 'priced')) or not 0 <= row['priced'] <= row['measured'] <= row['turns']:
            raise ValueError('invalid turn counts')
        if type(row['savings']) not in (int, float) or not math.isfinite(row['savings']):
            raise ValueError('invalid savings')
        for name in ('tokens', 'cost'):
            values = row[name]
            if not isinstance(values, dict) or set(values) != set(FIELDS) or not all(amount(v) for v in values.values()):
                raise ValueError('invalid components')
        if not all(type(v) is int for v in row['tokens'].values()):
            raise ValueError('invalid token counts')
        cost_sum += sum(row['cost'].values())
        token_sum += sum(row['tokens'].values())
    if total is not None and (not amount(total) or cost_sum > total + 1e-7):
        raise ValueError('components exceed reported cost')
    if tokens is not None and token_sum > tokens:
        raise ValueError('components exceed reported tokens')
