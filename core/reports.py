"""Cost and volume reports from completed tasks, grouped by the persisted job metadata."""
from datetime import date, datetime, time, timedelta


def day(value, default):
    try:
        candidate = date.fromisoformat(value)
        return candidate if 1970 <= candidate.year < 9999 else default
    except (TypeError, ValueError):
        return default


def summarize(conn, query):
    last = day(query.get('end'), date.today())
    first = day(query.get('start'), last - timedelta(days=29))
    if first > last:
        first, last = last, first
    first = max(first, last - timedelta(days=365))
    first_second = int(datetime.combine(first,time.min).timestamp())
    last_second = int(datetime.combine(last + timedelta(days=1),time.min).timestamp())
    user = query.get('q','').strip()[:254]
    params = (first_second,last_second,user)
    scope = """FROM jobs j JOIN users u ON u.id=j.user_id
        WHERE j.status='done' AND j.finished>=? AND j.finished<? AND instr(lower(u.email),lower(?))>0"""
    def rows(select, tail):
        return conn.execute(f'{select} {scope} {tail}', params).fetchall()
    totals = rows('SELECT j.currency,SUM(j.expense) expense','AND j.expense IS NOT NULL GROUP BY j.currency ORDER BY j.currency')
    models = rows('''SELECT j.channel_id,j.vendor,j.model_label,j.model_id,j.currency,SUM(j.image_count) images,
        COUNT(*) jobs,SUM(j.calls) calls,COUNT(j.expense) priced,SUM(j.expense) expense,
        SUM(j.input_tokens) input_tokens,SUM(j.cached_input_tokens) cached_input_tokens,
        SUM(j.image_input_tokens) image_input_tokens,SUM(j.output_tokens) output_tokens''',
        'GROUP BY j.channel_id,j.vendor,j.model_label,j.model_id,j.currency ORDER BY images DESC,j.model_label')
    leaders = rows('SELECT u.email,SUM(j.image_count) images,COUNT(*) jobs',
                   'GROUP BY u.id ORDER BY images DESC,jobs DESC,u.email LIMIT 100')
    order = query.get('order','new')
    orders = {'new':'j.finished DESC', 'old':'j.finished ASC', 'user':'u.email ASC,j.finished DESC',
              'images':'j.image_count DESC,j.finished DESC'}
    if order not in orders:
        order = 'new'
    recent = rows('SELECT j.*,u.email',f'ORDER BY {orders[order]} LIMIT 100')
    daily = rows("""SELECT strftime('%Y-%m-%d',j.finished,'unixepoch','localtime') day,
        j.channel_id,j.model_id,j.model_label,j.currency,SUM(j.image_count) images,SUM(j.expense) expense""",
        'GROUP BY day,j.channel_id,j.model_id,j.model_label,j.currency')
    series = {}
    for entry in daily:
        key = f"{entry['channel_id']}:{entry['model_id']}"
        series.setdefault(key, {'key':key,'label':entry['model_label'] or entry['model_id']})
    axis = {(first + timedelta(days=offset)).isoformat(): {'images':0,'USD':0,'CNY':0,'models':{key:{'images':0,'USD':0,'CNY':0} for key in series}}
            for offset in range((last-first).days+1)}
    for entry in daily:
        point = axis.get(entry['day'])
        if point is not None:
            key = f"{entry['channel_id']}:{entry['model_id']}"
            point['images'] += entry['images']
            point['models'][key]['images'] += entry['images']
            if entry['currency'] in ('USD','CNY') and entry['expense'] is not None:
                point[entry['currency']] += entry['expense']
                point['models'][key][entry['currency']] += entry['expense']
    chart = [{'day':name, **values} for name, values in axis.items()]
    return dict(cost_totals=totals, cost_rows=models, leaders=leaders, recent=recent, chart=chart,
                chart_series=list(series.values()),
                first=first.isoformat(), last=last.isoformat(), report_q=user, order=order)
