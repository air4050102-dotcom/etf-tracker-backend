"""
ETF 配息追蹤主程式

執行模式：
  python etf_tracker.py monthly   # 月初追蹤：本月除息預告（含配息頻率）
  python etf_tracker.py test      # 開發測試：印出抓到的資料
"""
import os
import re
import sys
import json
import logging
from datetime import datetime, date, timedelta
from pathlib import Path

import requests

# ---------- 設定 ----------
GIST_ID = os.environ.get('GIST_ID')
GIST_TOKEN = os.environ.get('GIST_TOKEN', '')
TG_BOT_TOKEN = os.environ.get('TG_BOT_TOKEN')
TG_CHAT_ID = os.environ.get('TG_CHAT_ID')

DATA_DIR = Path(__file__).parent / 'data'
DATA_DIR.mkdir(exist_ok=True)

TWSE_ETF_DIV_URL = 'https://openapi.twse.com.tw/v1/exchangeReport/TWT49U'
TWSE_ETFDIV_URL = 'https://www.twse.com.tw/rwd/zh/ETF/etfDiv'

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('etf_tracker')


# ---------- 持股清單 ----------
def fetch_holdings() -> list[dict]:
    if not GIST_ID:
        raise RuntimeError('GIST_ID 環境變數未設定')

    headers = {'Accept': 'application/vnd.github+json'}
    if GIST_TOKEN:
        headers['Authorization'] = f'Bearer {GIST_TOKEN}'

    res = requests.get(f'https://api.github.com/gists/{GIST_ID}', headers=headers, timeout=30)
    res.raise_for_status()
    data = res.json()

    if 'holdings.json' not in data['files']:
        raise RuntimeError('Gist 中找不到 holdings.json')

    parsed = json.loads(data['files']['holdings.json']['content'])
    holdings = parsed.get('holdings', [])
    log.info(f'從 Gist 載入 {len(holdings)} 筆持股')
    return holdings


# ---------- ETF 配息資料 ----------
def fetch_etf_dividends(with_history: bool = False) -> list[dict]:
    try:
        res = requests.get(TWSE_ETF_DIV_URL, timeout=30, headers={
            'User-Agent': 'Mozilla/5.0 (compatible; etf-tracker/1.0)'
        })
        res.raise_for_status()
        data = res.json()
        log.info(f'TWSE OpenAPI 回傳 {len(data)} 筆資料')
        return _normalize_twse_openapi_data(data)
    except Exception as e:
        log.warning(f'TWSE OpenAPI 抓取失敗: {e}')

    try:
        params = {}
        if with_history:
            today = date.today()
            year_ago = today - timedelta(days=400)
            params = {
                'startDate': year_ago.strftime('%Y%m%d'),
                'endDate': today.strftime('%Y%m%d'),
                'response': 'json',
            }
        res = requests.get(TWSE_ETFDIV_URL, params=params, timeout=30, headers={
            'User-Agent': 'Mozilla/5.0'
        })
        res.raise_for_status()
        data = res.json()
        log.info(f'TWSE rwd endpoint 回傳 keys: {list(data.keys())}')
        return _normalize_twse_rwd_data(data)
    except Exception as e:
        log.error(f'rwd endpoint 也失敗: {e}')
        return []


def _normalize_twse_openapi_data(raw: list[dict]) -> list[dict]:
    result = []
    for r in raw:
        symbol = (r.get('證券代號') or r.get('Code') or r.get('SecuritiesCode') or '').strip()
        name = (r.get('證券簡稱') or r.get('Name') or '').strip()
        ex_date = (r.get('除息交易日') or r.get('ExDividendTradingDate') or '').strip()
        pay_date = (r.get('收益分配發放日') or r.get('DistributionDate') or '').strip()
        cash_str = (r.get('收益分配金額 (每受益權單位)') or r.get('收益分配金額') or
                    r.get('CashDividend') or '').strip()

        if not symbol or not cash_str:
            continue
        try:
            cash = float(str(cash_str).replace(',', ''))
        except ValueError:
            continue

        result.append({
            'symbol': symbol, 'name': name,
            'ex_date': _normalize_date(ex_date),
            'pay_date': _normalize_date(pay_date),
            'cash_dividend': cash,
        })
    return result


def _normalize_twse_rwd_data(raw: dict) -> list[dict]:
    fields = raw.get('fields', [])
    rows = raw.get('data', [])
    if not fields or not rows:
        return []

    def find_idx(prefix):
        for i, f in enumerate(fields):
            if f.startswith(prefix):
                return i
        return -1

    idx_symbol = find_idx('證券代號')
    idx_name = find_idx('證券簡稱')
    idx_ex = find_idx('除息交易日')
    idx_pay = find_idx('收益分配發放日')
    idx_cash = find_idx('收益分配金額')

    result = []
    for row in rows:
        try:
            symbol = str(row[idx_symbol]).strip() if idx_symbol >= 0 else ''
            name = str(row[idx_name]).strip() if idx_name >= 0 else ''
            ex_date_raw = row[idx_ex] if idx_ex >= 0 else ''
            pay_date_raw = row[idx_pay] if idx_pay >= 0 else ''
            cash_raw = row[idx_cash] if idx_cash >= 0 else None

            if cash_raw is None or cash_raw == '':
                continue

            try:
                cash = float(str(cash_raw).replace(',', ''))
            except (ValueError, TypeError):
                continue

            if not symbol:
                continue

            result.append({
                'symbol': symbol, 'name': name,
                'ex_date': _normalize_date(str(ex_date_raw) if ex_date_raw else ''),
                'pay_date': _normalize_date(str(pay_date_raw) if pay_date_raw else ''),
                'cash_dividend': cash,
            })
        except (IndexError, KeyError) as e:
            log.warning(f'解析資料列失敗: {e}, row={row}')
            continue

    log.info(f'解析後得到 {len(result)} 筆有效配息資料')
    return result


def _normalize_date(s: str) -> str:
    if not s:
        return ''
    s = str(s).strip()
    if not s or s.lower() == 'null' or s == 'None':
        return ''

    m = re.match(r'(\d{2,3})年(\d{1,2})月(\d{1,2})日', s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f'{y + 1911}-{mo:02d}-{d:02d}'

    if re.fullmatch(r'\d{8}', s):
        return f'{s[:4]}-{s[4:6]}-{s[6:]}'

    s_norm = s.replace('/', '-').replace('.', '-')
    parts = s_norm.split('-')
    if len(parts) == 3:
        try:
            y_int, m_int, d_int = int(parts[0]), int(parts[1]), int(parts[2])
            if y_int < 1911:
                y_int += 1911
            return f'{y_int}-{m_int:02d}-{d_int:02d}'
        except ValueError:
            pass

    return s


# ---------- 配息頻率推論 ----------
def infer_frequency(symbol: str, all_dividends: list[dict]) -> str:
    """
    從歷史除息資料推論配息頻率。

    規則：先用「過去 12 個月除息次數」歸類成 月月配/季配/半年配/年配，
    其他次數則歸類為「不定期」。對於非月月配的標的，再附上實際除息月份。

    回傳格式範例：
      '月月配'              （次數 ≥ 10）
      '(1.4.7.10)季配'      （次數 = 4，列出 4 個月份）
      '(5.11)半年配'        （次數 = 2）
      '(7)年配'             （次數 = 1）
      '(1.6.9)不定期'       （其他次數）
      ''                    （無資料）
    """
    today = date.today()
    one_year_ago = today - timedelta(days=370)

    # 過去 12 個月所有除息事件（不去重，用次數判斷）
    recent_year_dates = []
    # 觀察視窗（13 個月過去 + 7 個月未來）的除息月份（去重，用於顯示）
    earliest = today - timedelta(days=400)
    latest = today + timedelta(days=210)
    months_in_window = set()

    for d in all_dividends:
        if d['symbol'] != symbol or not d['ex_date']:
            continue
        try:
            ex = datetime.strptime(d['ex_date'], '%Y-%m-%d').date()
        except ValueError:
            continue
        if one_year_ago <= ex <= today:
            recent_year_dates.append(ex)
        if earliest <= ex <= latest:
            months_in_window.add(ex.month)

    n = len(recent_year_dates)

    # 月月配（10+ 次）→ 不附月份
    if n >= 10:
        return '月月配'

    if not months_in_window:
        return ''

    months_str = '.'.join(str(m) for m in sorted(months_in_window))

    if n == 4:
        return f'({months_str})季配'
    if n == 2:
        return f'({months_str})半年配'
    if n == 1:
        return f'({months_str})年配'

    # 其他次數：不定期
    return f'({months_str})不定期'


def _estimate_annual_yield(cash_per_share: float, cost_price: float, freq: str):
    """根據頻率字串估算年化殖利率，無法估算則回傳 None"""
    if not cost_price or cost_price <= 0 or not freq:
        return None
    if freq == '月月配':
        n = 12
    elif '季配' in freq:
        n = 4
    elif '半年配' in freq:
        n = 2
    elif '年配' in freq:
        n = 1
    else:
        return None
    return cash_per_share * n / cost_price * 100


# ---------- 通知 ----------
def send_telegram(text: str):
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        log.warning('Telegram 未設定，僅 print')
        print(text)
        return

    url = f'https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage'
    payload = {
        'chat_id': TG_CHAT_ID,
        'text': text,
        'parse_mode': 'HTML',
        'disable_web_page_preview': True,
    }
    try:
        res = requests.post(url, json=payload, timeout=15)
        res.raise_for_status()
        log.info('Telegram 訊息已送出')
    except Exception as e:
        log.error(f'Telegram 送出失敗: {e}')


# ---------- 模式：月初追蹤 ----------
def run_monthly():
    holdings = fetch_holdings()
    if not holdings:
        log.warning('無持股資料')
        return

    dividends = fetch_etf_dividends(with_history=True)
    if not dividends:
        send_telegram('⚠️ <b>ETF 配息追蹤</b>\n\n抓不到配息資料，請檢查 Action log。')
        return

    today = date.today()
    year, month = today.year, today.month
    holding_map = {h['symbol']: h for h in holdings}

    # 為所有持股推論配息頻率
    holdings_freq = {}
    for h in holdings:
        holdings_freq[h['symbol']] = infer_frequency(h['symbol'], dividends)
        log.info(f'{h["symbol"]} 推論頻率: {holdings_freq[h["symbol"]] or "(無歷史資料)"}')

    # 計算今年累計（用 pay_date 判定：實際在今年入帳的才算）
    ytd_per_symbol = {}
    for d in dividends:
        if not d['pay_date'] or d['symbol'] not in holding_map:
            continue
        try:
            pay = datetime.strptime(d['pay_date'], '%Y-%m-%d').date()
        except ValueError:
            continue
        if pay.year == year:
            ytd_per_symbol.setdefault(d['symbol'], []).append((pay, d['cash_dividend']))

    ytd_amount_per_symbol = {}
    ytd_total = 0
    for sym, events in ytd_per_symbol.items():
        h = holding_map[sym]
        amt = sum(cash * h['shares'] for _, cash in events)
        ytd_amount_per_symbol[sym] = amt
        ytd_total += amt

    # 篩本月發放（pay_date）且持有的標的
    matched = []
    for d in dividends:
        if not d['pay_date']:
            continue
        try:
            pay = datetime.strptime(d['pay_date'], '%Y-%m-%d').date()
        except ValueError:
            continue
        if pay.year == year and pay.month == month and d['symbol'] in holding_map:
            h = holding_map[d['symbol']]
            est = d['cash_dividend'] * h['shares']
            matched.append({**d, **h, 'estimated': est, 'pay': pay})

    matched.sort(key=lambda x: x['pay'])

    # 組訊息
    lines = [f'📅 <b>{year} 年 {month} 月 ETF 配息追蹤</b>\n']

    if matched:
        total = 0
        lines.append('本月發放配息：')
        for m in matched:
            lots = m['shares'] / 1000
            freq = holdings_freq.get(m['symbol'], '')
            freq_str = f'（{freq}）' if freq else ''
            yield_str = ''
            if m.get('costPrice'):
                annual_yield = _estimate_annual_yield(
                    m['cash_dividend'], m['costPrice'], freq
                )
                if annual_yield is not None:
                    yield_str = f'\n  殖利率(年化估): {annual_yield:.2f}%'
            ytd_amt = ytd_amount_per_symbol.get(m['symbol'], 0)
            lines.append(
                f'\n• <b>{m["symbol"]}</b>{freq_str} {m["name"]}\n'
                f'  除息 {m["ex_date"]}  發放 {m["pay_date"]}\n'
                f'  每股 {m["cash_dividend"]:.4f} 元\n'
                f'  持有 {lots:.2f} 張 → 入帳 <b>{m["estimated"]:,.0f}</b> 元\n'
                f'  今年累計已領: {ytd_amt:,.0f} 元'
                + yield_str
            )
            total += m['estimated']
        lines.append(
            f'\n\n本月入帳總額：<b>{total:,.0f}</b> 元'
            f'\n今年累計已領總配息：<b>{ytd_total:,.0f}</b> 元'
        )
    else:
        lines.append('本月持股無配息發放，或資料尚未公告。')
        if ytd_total > 0:
            lines.append(f'\n今年累計已領總配息：<b>{ytd_total:,.0f}</b> 元')

    # 其他持股配息頻率
    matched_symbols = {m['symbol'] for m in matched}
    other_holdings = [h for h in holdings if h['symbol'] not in matched_symbols]
    if other_holdings:
        lines.append('\n\n<b>其他持股配息頻率：</b>')
        for h in other_holdings:
            freq = holdings_freq.get(h['symbol'], '')
            freq_str = freq if freq else '資料不足'
            lines.append(f'• {h["symbol"]} {freq_str}')

    send_telegram('\n'.join(lines))


# ---------- main ----------
def main():
    if len(sys.argv) < 2:
        print('Usage: python etf_tracker.py [monthly|test]')
        sys.exit(1)

    mode = sys.argv[1]
    log.info(f'執行模式: {mode}')

    if mode == 'monthly':
        run_monthly()
    elif mode == 'test':
        holdings = fetch_holdings()
        print(f'持股: {json.dumps(holdings, ensure_ascii=False, indent=2)}')
        dividends = fetch_etf_dividends(with_history=True)
        print(f'\n抓到 {len(dividends)} 筆配息資料')
        for h in holdings:
            freq = infer_frequency(h['symbol'], dividends)
            print(f'  {h["symbol"]} 頻率: {freq}')
    else:
        print(f'未知模式: {mode}')
        sys.exit(1)


if __name__ == '__main__':
    main()
