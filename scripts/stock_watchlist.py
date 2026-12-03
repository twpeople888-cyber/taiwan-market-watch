"""Refresh the daily report's stock watchlist from dated exchange disclosures."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from html import escape, unescape
import json
from pathlib import Path
import re
from statistics import mean
from time import sleep
from urllib.parse import urlencode
from urllib.request import Request, urlopen

TWSE = 'https://www.twse.com.tw'
TPEX = 'https://www.tpex.org.tw/www/zh-tw'
MOPS = 'https://mops.twse.com.tw/'
ETF_NEWS = f'{TWSE}/zh/ETFortune/announcementList'
NEWS = {
    'tw': 'https://openapi.twse.com.tw/v1/opendata/t187ap04_L',
    'ot': 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O',
}
STYLE_START = '<!-- stock-watchlist-style:start -->'
STYLE_END = '<!-- stock-watchlist-style:end -->'
BLOCK_START = '<!-- stock-watchlist:start -->'
BLOCK_END = '<!-- stock-watchlist:end -->'
MARKETS = {'tw': '上市', 'ot': '上櫃'}
INDEX_NAMES = {'tw': '加權指數', 'ot': '櫃買指數'}
STATE_PATH = Path('docs/data/stock-watchlist.json')


def endpoint(kind, day):
    packed = day.replace('-', '')
    slashed = day.replace('-', '/')
    endpoints = {
        'tw-index': (f'{TWSE}/exchangeReport/FMTQIK', {'date': packed}),
        'ot-index': (f'{TPEX}/afterTrading/tradingIndex', {'date': slashed}),
        'tw-quote': (f'{TWSE}/exchangeReport/MI_INDEX', {'date': packed, 'type': 'ALLBUT0999'}),
        'ot-quote': (f'{TPEX}/afterTrading/dailyQuotes', {'date': slashed, 'type': 'DailyClose'}),
        'tw-flow': (f'{TWSE}/rwd/zh/fund/T86', {'date': packed, 'selectType': 'ALL'}),
        'ot-flow': (f'{TPEX}/insti/dailyTrade', {'date': slashed, 'type': 'Daily', 'id': ''}),
        'tw-margin': (f'{TWSE}/rwd/zh/marginTrading/MI_MARGN', {'date': packed, 'selectType': 'ALL'}),
        'ot-margin': (f'{TPEX}/margin/balance', {'date': slashed, 'id': ''}),
    }
    page, parameters = endpoints[kind]
    return f'{page}?{urlencode({"response":"json", **parameters})}'


def download(url):
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': '*/*'})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=18) as response:
                return response.read()
        except OSError:
            if attempt:
                raise
            sleep(1)


def get_market(kind, day, seed):
    local = seed / f'{kind}_{day}.json' if seed else None
    raw = local.read_bytes() if local and local.is_file() else download(endpoint(kind, day))
    payload = json.loads(raw)
    if payload.get('date') != day.replace('-', '') or payload.get('stat', '').lower() != 'ok':
        raise ValueError(f'{kind} {day}: unexpected date or empty exchange response')
    return payload


def roc_to_iso(value):
    year, month, day = map(int, value.split('/'))
    return date(year + 1911, month, day).isoformat()


def calendar(day, seed):
    month = date.fromisoformat(day).replace(day=1)
    dates = {}
    for _ in range(3):
        stamp = month.isoformat()
        tw = get_market('tw-index', stamp, seed)['data']
        ot = get_market('ot-index', stamp, seed)['tables'][0]['data']
        a = {roc_to_iso(row[0]): number(row[4]) for row in tw if roc_to_iso(row[0]) <= day}
        b = {roc_to_iso(row[0]): number(row[4]) for row in ot if roc_to_iso(row[0]) <= day}
        if set(a) != set(b):
            raise ValueError(f'TWSE and TPEx session dates disagree for {stamp[:7]}')
        dates.update({key: {'tw': a[key], 'ot': b[key]} for key in a})
        if len(dates) >= 21:
            break
        month = (month - timedelta(days=1)).replace(day=1)
    sessions = sorted(dates)[-21:]
    if len(sessions) < 21 or sessions[-1] != day:
        raise ValueError(f'{day}: no complete joint official trading calendar')
    return {session: dates[session] for session in sessions}


def text(value):
    return ' '.join(unescape(re.sub(r'<[^>]*>', '', str(value))).split())


def number(value):
    clean = str(value).strip().replace(',', '').replace('−', '-')
    return float(clean) if re.fullmatch(r'[+-]?\d+(?:\.\d+)?', clean) else None


def integer(value):
    clean = str(value).strip().replace(',', '').replace('−', '-')
    return int(clean) if re.fullmatch(r'[+-]?\d+', clean) else None


def select_table(payload, phrase):
    return next(table for table in payload['tables'] if phrase in table.get('title', ''))


def select_rows(kind, payload, codes):
    market, group = kind.split('-')
    if group == 'quote':
        if market == 'tw':
            table = select_table(payload, '每日收盤行情')
            fields = table['fields']
            close_at = fields.index('收盤價')
            volume_at = fields.index('成交股數')
            sign_at = fields.index('漲跌(+/-)')
            change_at = fields.index('漲跌價差')

            def quote(row):
                sign = text(row[sign_at])
                change = number(row[change_at])
                if change is not None and sign in ('+', '-', '', ' '):
                    change = -abs(change) if sign == '-' else abs(change)
                else:
                    change = None
                return {'name': row[1].strip(), 'close': number(row[close_at]),
                        'volume': integer(row[volume_at]), 'change': change}
        else:
            table = select_table(payload, '上櫃股票行情')
            fields = table['fields']
            close_at, volume_at, change_at = (fields.index(x) for x in ('收盤', '成交股數', '漲跌'))

            def quote(row):
                return {'name': row[1].strip(), 'close': number(row[close_at]),
                        'volume': integer(row[volume_at]), 'change': number(row[change_at])}
        return {row[0]: quote(row) for row in table['data'] if row[0] in codes}
    if group == 'flow':
        if market == 'tw':
            fields = payload['fields']
            cols = [fields.index(name) for name in ('外陸資買賣超股數(不含外資自營商)', '投信買賣超股數', '自營商買賣超股數')]
            rows = payload['data']
        else:
            table = select_table(payload, '三大法人買賣明細資訊')
            if table['columnNum'] != 25:
                raise ValueError('TPEx daily institutional columns changed')
            cols = [4, 13, 22]
            rows = table['data']
        result = {}
        for row in rows:
            if row[0] in codes:
                amounts = [integer(row[i]) for i in cols]
                if all(value is not None for value in amounts):
                    result[row[0]] = amounts
        return result
    if market == 'tw':
        table = select_table(payload, '融資融券彙總')
        fields = table['fields']
        prev_at, curr_at = fields.index('前日餘額'), fields.index('今日餘額')
    else:
        table = select_table(payload, '上櫃股票融資融券餘額')
        fields = table['fields']
        prev_at, curr_at = fields.index('前資餘額(張)'), fields.index('資餘額')
    return {row[0]: [integer(row[prev_at]), integer(row[curr_at])]
            for row in table['data'] if row[0] in codes}


def collect(state, sessions, seed):
    watchlist = state['watchlist']
    old = state['sessions']
    days = {day: dict(index=indices, **{key:old.get(day, {}).get(key, {}) for key in ('quote','flow','margin')})
            for day,indices in sessions.items()}
    codes = set(stock['code'] for stock in watchlist)
    recent = list(days)[-5:]
    latest = recent[-1]
    jobs = []
    for day in reversed(days):
        for group in ('quote', 'flow', 'margin'):
            if group != 'quote' and day not in recent:
                continue
            for market in MARKETS:
                applicable = {stock['code'] for stock in watchlist if stock['market'] == market}
                checked = old.get(day, {}).get('sources', {}).get(f'{market}-{group}') is True
                if day == latest or not checked or not applicable <= set(old.get(day, {}).get(group, {})):
                    jobs.append((market, group, day))
    for day, entry in days.items():
        entry['sources'] = dict(old.get(day, {}).get('sources', {}))

    def fetch(job):
        market, group, day = job
        kind = f'{market}-{group}'
        try:
            return job, select_rows(kind, get_market(kind, day, seed), codes), None
        except (OSError, ValueError, KeyError, StopIteration) as error:
            return job, {}, str(error)

    with ThreadPoolExecutor(max_workers=5) as pool:
        for (market,group,day), values, failure in pool.map(fetch, jobs):
            if failure is not None:
                print(f'{day} {market}-{group}: {failure}')
                continue
            allowed = {stock['code'] for stock in watchlist if stock['market']==market}
            current = {code:data for code,data in days[day][group].items() if code not in allowed}
            current.update({code:data for code,data in values.items() if code in allowed})
            days[day][group] = current
            days[day]['sources'][f'{market}-{group}'] = True
    return days


def message_date(value):
    if not re.fullmatch(r'\d{7}', str(value)):
        return None
    return roc_to_iso(f'{value[:3]}/{value[3:5]}/{value[5:]}')


def announcement_data(report_date, watchlist, seed):
    messages = {stock['code']: [] for stock in watchlist}
    checked = {}

    def get(kind, url):
        local = seed / f'{kind}_{report_date}.json' if seed else None
        return local.read_bytes() if local and local.is_file() else download(url)

    for market, url in NEWS.items():
        try:
            rows = json.loads(get(f'{market}-news', url))
            dates = [day for row in rows if (day := message_date(row.get('發言日期')))]
            if dates:
                checked[market] = max(dates)
            for row in rows:
                code = row.get('公司代號', row.get('SecuritiesCompanyCode'))
                day = message_date(row.get('發言日期'))
                if code in messages and day == report_date:
                    title = text(row.get('主旨 ', row.get('主旨', '')))
                    if title:
                        messages[code].append((day, title, MOPS))
        except (OSError, ValueError, TypeError) as error:
            print(f'{market} announcements: {error}')

    try:
        feed = get('etf-news', ETF_NEWS).decode('utf-8')
        table = re.search(r'<table\b.*?</table>', feed, re.S)
        if table:
            etfs = [stock['code'] for stock in watchlist if stock['kind'] == 'ETF']
            dates = []
            for row in re.findall(r'<tr\b[^>]*>.*?</tr>', table[0], re.S):
                cells = [text(value) for value in re.findall(r'<td\b[^>]*>(.*?)</td>', row, re.S)]
                if len(cells) < 3:
                    continue
                stamp = re.search(r'\d{4}\.\d{2}\.\d{2}', cells[-2])
                if not stamp:
                    continue
                day = stamp[0].replace('.', '-')
                dates.append(day)
                title = re.sub(r'^消息標題\s*', '', cells[-1]).strip()
                for code in etfs:
                    if day == report_date and re.search(rf'(?<![0-9A-Z]){code}(?![0-9A-Z])', title):
                        messages[code].append((day, title, ETF_NEWS))
            if dates:
                checked['etf'] = max(dates)
    except (OSError, UnicodeError) as error:
        print(f'ETF announcements: {error}')
    return messages, checked


def fmt(value, digits=2, suffix=''):
    return '—' if value is None else f'{value:,.{digits}f}{suffix}'


def signed(value, digits=2, suffix='', color=False):
    if value is None:
        return '—'
    sign = '−' if value < 0 else '+' if value > 0 else ''
    shown = sign + fmt(abs(value), digits, suffix)
    if color and value:
        cls = 'stock-buy' if value > 0 else 'stock-sell'
        return f'<span class="{cls}">{shown}</span>'
    return shown


def past_return(current, prior):
    if current is None or not prior:
        return None
    return (current / prior - 1) * 100


def quote_of(days, day, code):
    return days[day]['quote'].get(code, {})


def daily_move(quote):
    price = quote.get('close')
    change = quote.get('change')
    if price is None or change is None or price - change <= 0:
        return None
    return change / (price - change) * 100


def margin_for(entry, code):
    prior, current = entry['margin'].get(code, (None, None))
    return current, None if current is None or prior is None else current - prior


def flow_amount(shares):
    return signed(shares / 1000 if shares is not None else None, 3, color=True)


def flow_for(entry, code):
    return [flow_amount(shares) for shares in entry['flow'].get(code, (None, None, None))]


def table(headers, rows, label, *, sort_values=None):
    sortable = sort_values is not None
    group_role = ' role="rowgroup"' if sortable else ''
    row_role = ' role="row"' if sortable else ''
    heading_role = ' role="columnheader"' if sortable else ''
    columns = []
    for name in headers:
        heading = name
        if sortable:
            heading = (f'<button type="button" class="stock-sort-button">{name}'
                       '<span class="stock-sort-icon" aria-hidden="true"></span></button>')
        columns.append(f'<th scope="col"{heading_role}>{heading}</th>')
    rendered_rows = []
    for cells, keys in zip(rows, sort_values if sortable else [None]*len(rows), strict=True):
        rendered_cells = []
        for i, value in enumerate(cells):
            attribute = ''
            if keys is not None:
                key = '' if keys[i] is None else escape(str(keys[i]), quote=True)
                attribute = f' data-sort-value="{key}"'
                attribute += ' role="rowheader"' if i == 0 else ' role="cell"'
                if i != 0:
                    value = f'<span class="stock-cell-label" aria-hidden="true">{headers[i]}</span>{value}'
            if i == 0:
                rendered_cells.append(f'<th scope="row"{attribute}>{value}</th>')
            else:
                rendered_cells.append(f'<td{attribute}>{value}</td>')
        rendered_rows.append(f'<tr{row_role}>' + ''.join(rendered_cells) + '</tr>')
    content = '\n'.join(rendered_rows)
    table_attribute = ' data-stock-sortable role="table"' if sortable else ''
    wrapper = 'stock-overview' if sortable else 'scroll'
    return (f'<div class="{wrapper}"><table aria-label="{escape(label, quote=True)}"{table_attribute}>'
            f'<thead{group_role}><tr{row_role}>{"".join(columns)}</tr></thead>'
            f'<tbody{group_role}>{content}</tbody></table></div>')


def source_link(label, link):
    return f'<a href="{escape(link, quote=True)}">{escape(label)}</a>'


def news_markup(code, feed, report_date, messages, checked):
    found = messages[code]
    if found:
        return ('<ul class="stock-news">' + ''.join(
            f'<li><time datetime="{day}">{day}</time> {source_link(title, url)}</li>' for day,title,url in found)
            + '</ul>')
    feed_date = checked.get(feed)
    if not feed_date:
        return '<p class="stock-note">公告來源待核實。</p>'
    if feed_date < report_date:
        return f'<p class="stock-note">公告來源最新發言日 {feed_date}，本日公告待更新。</p>'
    return '<p class="stock-note">追蹤的官方公告清單本日未列此標的。</p>'


def render(state, report_date, messages, checked):
    days = state['sessions']
    sessions = list(days)
    current_day, previous_day = sessions[-1], sessions[-2]
    current = days[current_day]
    overview = []
    overview_sort_values = []
    detail = []
    for stock in state['watchlist']:
        code, market, kind = (stock[key] for key in ('code', 'market', 'kind'))
        quote = quote_of(days, current_day, code)
        name = escape(quote.get('name') or stock.get('name') or code)
        label = f'{code} {name}'
        market_name = MARKETS[market] + (' ETF' if kind == 'ETF' else '')
        close = quote.get('close')
        day_move = daily_move(quote)
        index_move = past_return(current['index'][market], days[previous_day]['index'][market])
        relative = day_move - index_move if day_move is not None and index_move is not None else None
        prior_volumes = [quote_of(days, day, code).get('volume') for day in sessions[:-1]]
        average = mean(prior_volumes) if len(prior_volumes)==20 and all(n is not None for n in prior_volumes) else None
        volume = quote.get('volume')
        volume_ratio = volume/average if volume is not None and average else None
        balance, margin_change = margin_for(current, code)
        flows = current['flow'].get(code, (None, None, None))
        total_flow = sum(flows) if None not in flows else None
        moves = [
            [past_return(close, quote_of(days, sessions[-(period+1)], code).get('close')),
             past_return(current['index'][market], days[sessions[-(period+1)]]['index'][market])]
            for period in (5,20)
        ]
        overview.append([
            f'<a href="#stock-{code}" data-stock-target="stock-{code}">{label}</a><small>{market_name}</small>',
            fmt(close), signed(day_move,2,'%'), signed(relative,2), fmt(volume/1000 if volume is not None else None,3),
            *(flow_amount(value) for value in flows), flow_amount(total_flow), signed(margin_change,0)
        ])
        overview_sort_values.append([
            code, close, round(day_move, 2) if day_move is not None else None,
            round(relative, 2) if relative is not None else None, volume,
            *flows, total_flow, margin_change
        ])
        daily = []
        for day in sessions[-5:]:
            data = days[day]
            daily_quote = quote_of(days,day,code)
            vol = daily_quote.get('volume')
            day_balance, day_margin_change = margin_for(data,code)
            daily.append([
                day[5:].replace('-', '/'), fmt(daily_quote.get('close')), signed(daily_move(daily_quote),2,'%'),
                fmt(vol/1000 if vol is not None else None,3), *flow_for(data,code), fmt(day_balance,0), signed(day_margin_change,0)
            ])
        movement_rows = [[f'{period} 交易日', signed(change,2,'%'), signed(base,2,'%'),
                          signed(change-base if change is not None and base is not None else None,2)]
                         for period,(change,base) in zip((5,20), moves, strict=True)]
        stats = (f'<p class="stock-stats"><strong>近 20 日均量</strong> {fmt(average/1000 if average is not None else None,3," 張")}'
                 f'<span><strong>當日量／均量</strong> {fmt(volume_ratio,2," 倍")}</span></p>')
        latest_financing = (
            '<p class="stock-note">融資表未列此標的。</p>' if balance is None and current['sources'].get(f'{market}-margin')
            else '<p class="stock-note">本日融資資料待核實。</p>' if balance is None else ''
        )
        if day_move is None or relative is None:
            summary = ''
        else:
            relative_text = ('領先' if relative > 0 else '落後') + fmt(abs(relative), 2, ' 個百分點') if round(relative, 2) else '表現相同'
            summary = f'<p class="stock-readout">當日漲跌 {signed(day_move,2,"%")}，相對{INDEX_NAMES[market]}{relative_text}。</p>'
        if code == '00631L':
            issuer = source_link('元大投信基金資料', 'https://www.yuantaetfs.com/product/detail/00631L/Basic_information')
            summary += (
                '<p class="stock-note">本基金以臺灣50指數的單日正向兩倍報酬為追蹤目標。'
                '多日報酬受每日槓桿重設及複利影響。本表的相對大盤欄以加權指數為比較基準。'
                f' {issuer}</p>'
            )
        detail.append(
            f'<details class="stock-details" id="stock-{code}"><summary><strong>{label}</strong> '
            f'<span>{market_name}</span></summary><div class="stock-detail-body">{summary}{stats}'
            + table(['期間','個股漲跌','大盤漲跌','相對大盤（百分點）'],movement_rows,f'{code} 期間表現')
            + '<h3>最近五個交易日</h3>'
            + table(['交易日','收盤（元）','日漲跌','成交量（張）','外資（張）','投信（張）','自營商（張）','融資餘額（張）','融資日增減（張）'],
                    daily,f'{code} 最近五個交易日明細')
            + latest_financing + '<h3>重要公告</h3>'
            + news_markup(code,'etf' if kind=='ETF' else market,report_date,messages,checked)
            + '</div></details>')
    sources = [
        ('上市收盤','tw-quote'), ('上櫃收盤','ot-quote'), ('上市法人','tw-flow'), ('上櫃法人','ot-flow'),
        ('上市融資','tw-margin'), ('上櫃融資','ot-margin'), ('加權指數','tw-index'), ('櫃買指數','ot-index')
    ]
    exact_sources = [source_link(label,endpoint(kind,current_day)) for label,kind in sources]
    exact_sources.extend([source_link('公開資訊觀測站',MOPS),source_link('證交所 ETF 公告',ETF_NEWS)])
    notes = ('上市比較加權指數，上櫃比較櫃買指數。5 日與 20 日漲跌按期間收盤價計算，'
             '均量採當日前 20 個交易日。外資及陸資採不含外資自營商，自營商包含自行買賣與避險。'
             '三大法人合計為外資、投信、自營商淨額加總。'
             '成交量及法人股數以 1,000 股換算 1 張，買超紅色、賣超綠色。「—」表示缺少有效公布值或無可比價格。')
    carried = '（沿用最近交易日）' if report_date != current_day else ''
    return (
        '<section class="card" id="stock-watchlist"><h2>個股追蹤</h2>'
        f'<p class="stock-note">資料日 <time datetime="{current_day}">{current_day}</time>{carried}'
        f'・{len(overview)} 檔標的・點選欄名排序，點選名稱查看明細</p>'
        + table(['代號／名稱','收盤（元）','日漲跌','相對大盤（百分點）','成交量（張）','外資（張）','投信（張）','自營商（張）','三大法人合計（張）','融資日增減（張）'],
                overview,'個股追蹤總覽',sort_values=overview_sort_values)
        + f'<p class="stock-note">{notes}</p>'
        + ''.join(detail) + '<p class="stock-sources">'+' · '.join(exact_sources)+'</p></section>'
    )


STYLE = '''
<style id="stock-watchlist-styles">
#stock-watchlist table{font-variant-numeric:tabular-nums}
#stock-watchlist table th,#stock-watchlist table td{white-space:nowrap}
#stock-watchlist table tbody th{font-weight:550}
#stock-watchlist table small{display:block;color:var(--muted);font-size:.76rem;font-weight:400}
#stock-watchlist .stock-overview{container-type:inline-size}
#stock-watchlist [data-stock-sortable]{width:100%;table-layout:fixed;font-size:.82rem}
#stock-watchlist [data-stock-sortable] :is(th,td){padding:.48rem .24rem;white-space:normal;overflow-wrap:anywhere;vertical-align:middle}
@container (width > 870px){
  #stock-watchlist [data-stock-sortable] thead th:first-child{width:15%}
  #stock-watchlist [data-stock-sortable] thead th:nth-child(2){width:8%}
  #stock-watchlist [data-stock-sortable] thead th:nth-child(3){width:7.5%}
  #stock-watchlist [data-stock-sortable] thead th:nth-child(4){width:8%}
  #stock-watchlist [data-stock-sortable] thead th:nth-child(5){width:12%}
  #stock-watchlist [data-stock-sortable] thead th:nth-child(n+6):nth-child(-n+8){width:9.5%}
  #stock-watchlist [data-stock-sortable] thead th:nth-child(9){width:11%}
  #stock-watchlist [data-stock-sortable] thead th:nth-child(10){width:10%}
}
#stock-watchlist .stock-cell-label{display:none}
#stock-watchlist .stock-sort-button{display:inline-flex;align-items:center;gap:.25em;max-width:100%;padding:.2em 0;border:0;background:none;color:inherit;font:inherit;text-align:inherit;cursor:pointer}
#stock-watchlist .stock-sort-button:hover{color:var(--blue)}
#stock-watchlist .stock-sort-button:focus-visible{outline:2px solid var(--blue);outline-offset:3px}
#stock-watchlist .stock-sort-icon{min-width:1em;text-align:center;color:var(--muted);font-size:.75em}
#stock-watchlist .stock-sort-icon::before{content:"↕"}
#stock-watchlist th[aria-sort="ascending"] .stock-sort-icon::before{content:"▲";color:var(--blue)}
#stock-watchlist th[aria-sort="descending"] .stock-sort-icon::before{content:"▼";color:var(--blue)}
#stock-watchlist .stock-buy{color:#a32f49}
#stock-watchlist .stock-sell{color:#086a58}
#stock-watchlist .stock-note,#stock-watchlist .stock-sources{color:var(--muted);font-size:.86rem}
#stock-watchlist .stock-details{border:1px solid var(--line);border-radius:10px;margin:.55rem 0;background:#f8fbff;scroll-margin-top:95px}
#stock-watchlist .stock-details:target{border-color:var(--blue)}
#stock-watchlist .stock-details summary{border:0;padding:10px 12px;background:transparent;color:var(--ink);cursor:pointer}
#stock-watchlist .stock-details summary span{margin-left:.45rem;color:var(--muted);font-size:.8rem}
#stock-watchlist .stock-detail-body{padding:0 12px 12px}
#stock-watchlist .stock-detail-body h3{font-size:.95rem;margin:1rem 0 .25rem}
#stock-watchlist .stock-detail-body table{min-width:420px}
#stock-watchlist .stock-detail-body table[aria-label$="最近五個交易日明細"]{min-width:735px}
#stock-watchlist .stock-stats{display:flex;flex-wrap:wrap;gap:.35rem 1rem;font-size:.9rem}
#stock-watchlist .stock-readout{margin:.2rem 0;font-size:.94rem}
#stock-watchlist .stock-news{margin:.3rem 0;padding-left:1.3rem}
@container (max-width: 870px){
  #stock-watchlist [data-stock-sortable],#stock-watchlist [data-stock-sortable] :is(thead,tbody){display:block}
  #stock-watchlist [data-stock-sortable] thead tr{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,7rem),1fr));gap:.35rem}
  #stock-watchlist [data-stock-sortable] thead th{min-width:0;padding:0;text-align:left;border:0}
  #stock-watchlist [data-stock-sortable] .stock-sort-button{justify-content:space-between;width:100%;min-height:44px;padding:.35rem .5rem;border:1px solid var(--line);border-radius:6px;background:#f8fbff}
  #stock-watchlist [data-stock-sortable] th[aria-sort] .stock-sort-button{border-color:var(--blue);color:var(--blue)}
  #stock-watchlist [data-stock-sortable] tbody tr{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));margin-top:.7rem;padding:.45rem .55rem;border:1px solid var(--line);border-radius:9px}
  #stock-watchlist [data-stock-sortable] tbody :is(th,td){min-width:0;padding:.3rem .25rem;border:0;text-align:left}
  #stock-watchlist [data-stock-sortable] tbody th{grid-column:1/-1;border-bottom:1px solid var(--line);margin-bottom:.25rem}
  #stock-watchlist .stock-cell-label{display:block;margin-bottom:.1rem;color:var(--muted);font-size:.74rem}
}
@media(max-width:540px){
  #stock-watchlist .stock-details summary{padding:8px}
  #stock-watchlist .stock-detail-body{padding:0 8px 8px}
}
</style>'''

BEHAVIOR = '''
<script>
(() => {
  const watchlist = document.getElementById('stock-watchlist');
  function reveal(id) {
    const detail = document.getElementById(id);
    if (detail && watchlist.contains(detail) && detail.matches('details')) detail.open = true;
  }
  watchlist.addEventListener('click', event => {
    const link = event.target.closest('[data-stock-target]');
    if (link) reveal(link.dataset.stockTarget);
  });
  window.addEventListener('hashchange', () => reveal(location.hash.slice(1)));
  reveal(location.hash.slice(1));

  const overview = watchlist.querySelector('[data-stock-sortable]');
  const header = overview.tHead;
  const body = overview.tBodies[0];
  const initialRows = Array.from(body.rows);
  const originalOrder = new Map(initialRows.map((row, index) => [row, index]));
  let activeHeader = null;
  let ascending = false;

  header.addEventListener('click', event => {
    const button = event.target.closest('.stock-sort-button');
    if (!button) return;
    const cell = button.closest('th');
    const column = cell.cellIndex;
    ascending = cell === activeHeader ? !ascending : column === 0;
    if (activeHeader) activeHeader.removeAttribute('aria-sort');
    activeHeader = cell;
    cell.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');

    const ordered = initialRows.slice().sort((a, b) => {
      const first = a.cells[column].dataset.sortValue;
      const second = b.cells[column].dataset.sortValue;
      const original = originalOrder.get(a) - originalOrder.get(b);
      if (first === second) return original;
      if (first === '') return 1;
      if (second === '') return -1;
      const delta = column === 0 ? (first < second ? -1 : 1) : Number(first) - Number(second);
      return delta * (ascending ? 1 : -1) || original;
    });
    body.append(...ordered);
  });
})();
</script>'''

PRIVATE_STYLE = '''
<style>
:root{--ink:#172033;--muted:#5b687a;--line:#dbe3ef;--blue:#2356a8;--bg:#f4f7fb}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:system-ui,"Noto Sans TC",sans-serif;line-height:1.55}
main{max-width:1180px;margin:20px auto;padding:0 14px}
.card{padding:20px;background:#fff;border:1px solid var(--line);border-radius:14px}
h2{margin:0 0 .3rem}
a{color:var(--blue)}
.scroll{overflow:auto;max-width:100%}
table{width:100%;border-collapse:collapse;font-size:.9rem}
th,td{padding:8px;text-align:right;border-bottom:1px solid var(--line)}
th:first-child{text-align:left}
thead th{font-weight:650;color:var(--muted)}
summary:focus-visible,a:focus-visible{outline:2px solid var(--blue);outline-offset:3px}
@media(max-width:540px){main{margin:10px auto;padding:0 7px}.card{padding:12px}}
</style>'''


def private_page(section, report_date):
    return (
        '<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>個股追蹤｜{report_date}</title>' + PRIVATE_STYLE + STYLE
        + '</head><body><main>' + section + '</main>' + BEHAVIOR + '</body></html>\n'
    )


def put_block(html, start, end, content, anchor, *, after=False):
    block = start + '\n' + content + '\n' + end
    if html.count(start) == html.count(end) == 1:
        first, last = html.index(start), html.index(end)
        if first >= last:
            raise ValueError('watchlist block is out of order')
        remainder = html[last + len(end):].removeprefix('\n')
        html = html[:first] + remainder
    elif start in html or end in html:
        raise ValueError('watchlist markers are inconsistent')
    matches = list(re.finditer(anchor, html))
    if len(matches) != 1:
        raise ValueError('daily report insertion point is missing or ambiguous')
    match = matches[0]
    position = match.end() if after else match.start()
    if after and not html[:position].endswith('\n'):
        block = '\n' + block
    return html[:position] + block + '\n' + html[position:]


def render_page(original, section, report_date):
    if not re.search(r'<title>[^<]*'+re.escape(report_date)+r'</title>', original):
        raise ValueError(f'page is not the intended {report_date} report')
    html = put_block(original, STYLE_START, STYLE_END, STYLE, r'</head>')
    observation_section = r'<section\b[^>]*>\s*<h2>下一交易日五項觀察</h2>[\s\S]*?</section>\n?'
    html = put_block(html, BLOCK_START, BLOCK_END, section + BEHAVIOR, observation_section, after=True)
    if 'href="#stock-watchlist"' not in html:
        marker = '<a class="nav-btn" href="#report-sources">'
        if html.count(marker) != 1:
            raise ValueError('daily report navigation layout changed')
        html = html.replace(marker, '<a class="nav-btn" href="#stock-watchlist">個股追蹤</a>'+marker, 1)
    return html


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market-date', required=True)
    parser.add_argument('--report-date')
    parser.add_argument('--project', type=Path, default=Path(__file__).resolve().parent.parent)
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument('--stage-dir', type=Path)
    destination.add_argument('--private-dir', type=Path)
    parser.add_argument('--seed-dir', type=Path)
    parser.add_argument('--initial-list', type=Path)
    args = parser.parse_args()
    market_date = date.fromisoformat(args.market_date).isoformat()
    report_date = date.fromisoformat(args.report_date or market_date).isoformat()
    if report_date < market_date:
        raise ValueError('report date predates its market data')
    state_path = Path('stock-watchlist.json') if args.private_dir else STATE_PATH
    source = (args.private_dir or args.project)/state_path
    if not source.is_file():
        if not args.initial_list:
            raise ValueError(f'watchlist configuration missing: {source}')
        source = args.initial_list
    state = json.loads(source.read_text(encoding='utf-8'))
    codes = [entry['code'] for entry in state['watchlist']]
    if state['schema_version'] != 1 or len(codes) != len(set(codes)) or not codes or not all(re.fullmatch(r'[0-9A-Z]{4,6}', x) for x in codes):
        raise ValueError('invalid stock watchlist configuration')
    verified_dates = calendar(market_date, args.seed_dir)
    state['sessions'] = collect(state, verified_dates, args.seed_dir)
    market_session = state['sessions'][market_date]
    for stock in state['watchlist']:
        current = market_session['quote'].get(stock['code'])
        if current and current.get('name'):
            stock['name'] = current['name']
    messages, checked = announcement_data(report_date, state['watchlist'], args.seed_dir)
    section = render(state, report_date, messages, checked)
    if args.private_dir:
        page = private_page(section, report_date)
        outputs = {Path('index.html'): page, Path(f'reports/{report_date}.html'): page}
    else:
        pages = [Path('docs/index.html'), Path(f'docs/reports/{report_date}.html')]
        outputs = {path: render_page((args.project/path).read_text(encoding='utf-8'), section, report_date)
                   for path in pages}
    outputs[state_path] = json.dumps(state, ensure_ascii=False, indent=2)+'\n'
    output_root = args.private_dir or args.stage_dir or args.project
    for path, contents in outputs.items():
        target = output_root/path
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name+'.tmp')
        temp.write_text(contents, encoding='utf-8')
        temp.replace(target)
    available = {group: len(market_session[group]) for group in ('quote','flow','margin')}
    print(f'{report_date}: {len(codes)} tracked; published data coverage {available}; announcement feed dates {checked}')


if __name__ == '__main__':
    main()
