"""Macro regime dashboard. Python 3.11+, optional PostgreSQL."""
import csv, io, json, math, os, sqlite3, threading, time, urllib.request, urllib.parse, urllib.error, sys, base64, hmac
from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from bisect import bisect_right
from contextlib import contextmanager
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
# Neon CLI writes .env.local (or an existing .env); deployment env takes precedence.
from dotenv import load_dotenv
load_dotenv(ROOT / '.env.local', override=False)
load_dotenv(ROOT / '.env', override=False)
DB = os.getenv('DATABASE_URL')
SQLITE = os.getenv('SQLITE_PATH', str(ROOT / 'macro.sqlite3'))
FRED = {'oil':'DCOILBRENTEU','yield':'DGS2','vix':'VIXCLS','hy':'BAMLH0A0HYM2','sp500':'SP500'}
START = '2000-01-01'
LOCK = threading.Lock()
NY = ZoneInfo('America/New_York')
STATE = {'running':False,'last_attempt':None,'errors':{},'last_success':None}
RETRY_MINUTES=(5,15,30,60)
LEASE_MINUTES=60
LAST_PAYLOAD=None

def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')
@contextmanager
def connect():
    if DB:
        import psycopg
        conn=psycopg.connect(DB,connect_timeout=15)
    else:
        conn=sqlite3.connect(SQLITE, timeout=30)
    try:
        with conn:
            yield conn
    finally:
        conn.close()
def sql(s): return s.replace('?', '%s') if DB else s

def init():
    with connect() as c:
        c.execute('CREATE TABLE IF NOT EXISTS observations (series TEXT NOT NULL, day TEXT NOT NULL, value DOUBLE PRECISION NOT NULL, PRIMARY KEY(series, day))')
        c.execute('CREATE TABLE IF NOT EXISTS sync_status (series TEXT PRIMARY KEY, updated TEXT NOT NULL)')
        c.execute('CREATE TABLE IF NOT EXISTS daily_sync (day TEXT PRIMARY KEY, started TEXT NOT NULL, finished TEXT, errors TEXT NOT NULL DEFAULT \'{}\')')
        c.execute('CREATE TABLE IF NOT EXISTS daily_retry (day TEXT PRIMARY KEY, attempts INTEGER NOT NULL, next_retry TEXT)')

def retry(fn, delays=(2,5)):
    for delay in (*delays,None):
        try: return fn()
        except Exception:
            if delay is None: raise
            time.sleep(delay)

def persist(key, rows):
    if not rows: raise ValueError('No valid observations returned')
    if key in FRED or key in ('rsp','spy','dxy','adline','vx_curve'):
        if rows[-1][0]<(date.today()-timedelta(days=7)).isoformat():
            raise ValueError('Source returned stale observations')
    # Retry the same already fetched payload; transactions and upserts are idempotent.
    return retry(lambda: persist_once(key,rows))

def persist_once(key, rows):
    if not rows: raise ValueError('No valid observations returned')
    with connect() as c:
        cur=c.cursor()
        cur.executemany(sql('INSERT INTO observations (series, day, value) VALUES (?, ?, ?) ON CONFLICT(series,day) DO UPDATE SET value=excluded.value'), [(key,d,v) for d,v in rows])
        cur.execute(sql('INSERT INTO sync_status(series,updated) VALUES (?,?) ON CONFLICT(series) DO UPDATE SET updated=excluded.updated'),(key,now()))

def fetch(url):
    req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0 MacroDashboard/1.0','Accept':'text/csv,application/json,*/*'})
    with urllib.request.urlopen(req,timeout=25) as f:
        return f.read(12_000_000).decode('utf-8-sig')

def parse_csv(text, val_names):
    r=csv.DictReader(io.StringIO(text)); out=[]
    if not r.fieldnames: raise ValueError('Empty CSV')
    fields={x.strip().lower():x for x in r.fieldnames}
    dk=next((fields[k] for k in ('date','observation_date','day') if k in fields),None)
    vk=next((fields[k.lower()] for k in val_names if k.lower() in fields),None)
    if not dk or not vk: raise ValueError('Expected date/value columns, got '+str(r.fieldnames))
    for row in r:
        try:
            d=date.fromisoformat(row[dk].strip()[:10]).isoformat(); v=float(row[vk])
            if math.isfinite(v) and d<=date.today().isoformat(): out.append((d,v))
        except (ValueError,TypeError,AttributeError): pass
    return sorted(dict(out).items())

def fred(key, code):
    token=os.getenv('FRED_API_KEY')
    if token:
        p=urllib.parse.urlencode({'series_id':code,'api_key':token,'file_type':'json','observation_start':START})
        raw=json.loads(fetch('https://api.stlouisfed.org/fred/series/observations?'+p))
        rows=[]
        for r in raw['observations']:
            try:
                v=float(r['value'])
                if math.isfinite(v): rows.append((r['date'],v))
            except ValueError: pass
    else:
        rows=parse_csv(fetch('https://fred.stlouisfed.org/graph/fredgraph.csv?'+urllib.parse.urlencode({'id':code,'cosd':START})),[code])
    persist(key,rows)

def hy_archive():
    """Optional authorized historical ICE OAS CSV; preserve official observations."""
    path=os.getenv('HY_CSV_PATH'); url=os.getenv('HY_CSV_URL')
    if not path and not url: return
    source=fetch(url) if url else Path(path).read_text(encoding='utf-8-sig')
    rows=parse_csv(source,['BAMLH0A0HYM2','value','oas'])
    if not rows or any(v<0 or v>100 for _,v in rows): raise ValueError('Invalid HY spread history')
    with connect() as c:
        c.cursor().executemany(sql("INSERT INTO observations(series,day,value) VALUES ('hy',?,?) ON CONFLICT(series,day) DO NOTHING"),rows)

def daily_quality(rows, end_day=None):
    end_day=end_day or date.today()
    recent=[d for d,v in rows if d>=(end_day-timedelta(days=365)).isoformat() and d<=end_day.isoformat()]
    return len(recent)>=180 and recent[-1]>=(end_day-timedelta(days=10)).isoformat()

def yahoo_daily(symbol, first, last, adjusted=False):
    p1=int(datetime.combine(first,datetime.min.time(),tzinfo=timezone.utc).timestamp())
    p2=int(datetime.combine(last,datetime.min.time(),tzinfo=timezone.utc).timestamp())
    query=urllib.parse.urlencode({'period1':p1,'period2':p2,'interval':'1d','includeAdjustedClose':'true'})
    for host in ('query1.finance.yahoo.com','query2.finance.yahoo.com'):
        try:
            obj=json.loads(fetch('https://'+host+'/v8/finance/chart/'+urllib.parse.quote(symbol,safe='')+'?'+query))['chart']['result'][0]
            if obj.get('meta',{}).get('dataGranularity','1d')!='1d': raise ValueError('Non-daily data')
            indicators=obj['indicators']
            values=indicators['adjclose'][0]['adjclose'] if adjusted else indicators['quote'][0]['close']
            rows=[]
            for ts,v in zip(obj['timestamp'],values):
                d=datetime.fromtimestamp(ts,timezone.utc).date()
                if v is not None and math.isfinite(v) and first<=d<last: rows.append((d.isoformat(),float(v)))
            if rows: return sorted(dict(rows).items())
        except Exception:
            continue
    raise RuntimeError('Daily Yahoo history unavailable')

def yahoo_history(symbol, adjusted=False):
    first=date.fromisoformat(START); last=date.today()+timedelta(days=1)
    try: rows=yahoo_daily(symbol,first,last,adjusted)
    except Exception: rows=[]
    original_first=rows[0][0] if rows else None
    # Check the recent endpoint first during an outage; avoid dozens of futile yearly requests.
    if not daily_quality(rows):
        recent=yahoo_daily(symbol,last-timedelta(days=45),last,adjusted)
        if recent[-1][0]<(date.today()-timedelta(days=7)).isoformat(): raise ValueError('Stale Yahoo history')
        rows=sorted(dict(rows+recent).items())
    # Explicit yearly requests repair sparse responses rather than invent observations.
    by_day=dict(rows)
    for year in range(first.year,last.year+1):
        a=max(first,date(year,1,1)); b=min(last,date(year+1,1,1))
        if a>=b: continue
        if original_first and b.isoformat()<=original_first: continue
        duration=(b-a).days
        existing=sum(a.isoformat()<=d<b.isoformat() for d in by_day)
        if duration>=60 and existing>=duration*.5: continue
        if duration<60 and existing>=max(1,duration*.45): continue
        try: by_day.update(yahoo_daily(symbol,a,b,adjusted))
        except Exception: continue
    out=sorted(by_day.items())
    if not daily_quality(out): raise ValueError('Daily history remains sparse or stale')
    return out

def etf(key,ticker):
    url='https://stooq.com/q/d/l/?'+urllib.parse.urlencode({'s':ticker+'.us','i':'d','d1':'20000101','d2':date.today().strftime('%Y%m%d')})
    try:
        rows=parse_csv(fetch(url),['close'])
        if not daily_quality(rows): raise ValueError('Sparse Stooq history')
    except Exception:
        rows=yahoo_history(ticker.upper(),adjusted=True)
    persist(key,rows)

def dollar_index():
    # Actual ICE USD index, not a different trade-weighted dollar series.
    persist('dxy',yahoo_history('DX-Y.NYB'))

VX_HISTORY_START=date(2014,1,1)
VX_CDN='https://cdn.cboe.com/data/us/futures/market_statistics/historical_data/VX/'

def add_month(day,n):
    y,m=divmod(day.year*12+day.month-1+n,12)
    return date(y,m+1,1)

def vx_nominal_expiry(month):
    following=add_month(month,1)
    third_friday=following+timedelta(days=(4-following.weekday())%7+14)
    return third_friday-timedelta(days=30)

def parse_vx_contract(text,expiry):
    reader=csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or not {'Trade Date','Settle'}<=set(reader.fieldnames):
        raise ValueError('Invalid Cboe VX settlement CSV')
    out={}
    for row in reader:
        try:
            stamp=row['Trade Date'].strip()
            try: d=date.fromisoformat(stamp)
            except ValueError: d=datetime.strptime(stamp,'%m/%d/%Y').date()
            v=float(row['Settle'])
            if 0<v<math.inf and d<expiry: out[d]=v
        except (ValueError,TypeError,AttributeError): continue
    if not out: raise ValueError('No positive pre-expiry settlements')
    return out

def vx_contract(month):
    nominal=vx_nominal_expiry(month)
    # Monthly expiry moves one business day earlier for exchange holidays.
    for expiry in (nominal,nominal-timedelta(days=1)):
        try:
            return expiry,parse_vx_contract(fetch(VX_CDN+'VX_'+expiry.isoformat()+'.csv'),expiry)
        except urllib.error.HTTPError as e:
            if e.code not in (403,404): raise
    raise ValueError('Monthly VX contract unavailable')

def build_vx_curve(contracts,first,last):
    # Determine the nearest two unexpired monthly contracts before checking
    # quotes. Never substitute more distant contracts for missing settlements.
    expiries=sorted(contracts)
    days=sorted({d for rows in contracts.values() for d in rows if first<=d<=last})
    out=[]
    for d in days:
        j=bisect_right(expiries,d)
        if j+1>=len(expiries): continue
        a=contracts[expiries[j]].get(d); b=contracts[expiries[j+1]].get(d)
        if a is not None and b is not None and a>0 and b>0:
            out.append((d.isoformat(),a/b))
    return out

def sync_vx_curve():
    with connect() as c:
        latest=c.execute("SELECT MAX(day) FROM observations WHERE series='vx_curve'").fetchone()[0]
    last=datetime.now(NY).date()-timedelta(days=1)
    first=max(VX_HISTORY_START,date.fromisoformat(latest)-timedelta(days=14)) if latest else VX_HISTORY_START
    month=first.replace(day=1)
    end=add_month(last.replace(day=1),2)
    months=[]
    while month<=end:
        months.append(month); month=add_month(month,1)
    contracts=dict(vx_contract(m) for m in months[-3:])
    with ThreadPoolExecutor(max_workers=6) as pool:
        contracts.update(pool.map(vx_contract,months[:-3]))
    persist('vx_curve',build_vx_curve(contracts,first,last))

def actual_breadth():
    url=os.getenv('BREADTH_CSV_URL'); path=os.getenv('BREADTH_CSV_PATH')
    if not url and not path: return
    text=fetch(url) if url else Path(path).read_text(encoding='utf-8-sig')
    persist('adline',parse_csv(text,['value','adline','ad_line','advance_decline_line','close']))

def sync(only=None):
    if not LOCK.acquire(blocking=False): raise RuntimeError('Sync already running')
    STATE.update(running=True,last_attempt=now())
    jobs={k:(fred,k,v) for k,v in FRED.items()}
    jobs.update(rsp=(etf,'rsp','rsp'),spy=(etf,'spy','spy'),dxy=(dollar_index,),vx_curve=(sync_vx_curve,))
    if os.getenv('BREADTH_CSV_URL') or os.getenv('BREADTH_CSV_PATH'): jobs['adline']=(actual_breadth,)
    if os.getenv('HY_CSV_URL') or os.getenv('HY_CSV_PATH'): jobs['hy_archive']=(hy_archive,)
    if only is not None: jobs={k:v for k,v in jobs.items() if k in only}
    errors={}
    def task(k,job):
        try: retry(lambda: job[0](*job[1:]),delays=(3,))
        except Exception as e:
            # Do not expose connection strings, API keys or feed credentials.
            return k,type(e).__name__
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for f in [ex.submit(task,k,j) for k,j in jobs.items()]:
                e=f.result()
                if e: errors[e[0]]=e[1]
        STATE.update(errors=errors,last_success=now() if not errors else STATE['last_success'])
        return errors
    finally:
        STATE['running']=False; LOCK.release()

def load():
    with connect() as c:
        data={}
        for k,d,v in c.execute('SELECT series,day,value FROM observations ORDER BY series,day'):
            data.setdefault(k,[]).append([d,float(v)])
        updated=dict(c.execute('SELECT series,updated FROM sync_status'))
    return data,updated

def ratio(a,b):
    lookup=dict(b)
    return [[d,v/lookup[d]] for d,v in a if d in lookup and lookup[d]>0]

def dense(series, idx, n, max_days):
    return idx>=n-1 and (date.fromisoformat(series[idx][0])-date.fromisoformat(series[idx-n+1][0])).days<=max_days

def average(series, idx, n):
    return sum(v for _,v in series[idx-n+1:idx+1])/n

def relative(a,b):
    return a/b-1 if b else 0.

def momentum(change,threshold,positive_good=False):
    return 'STABLE' if abs(change)<=threshold else 'IMPROVING' if (change>0)==positive_good else 'DETERIORATING'

def signal_details(series, idx, kind, aux):
    if kind=='vix':
        value=series[idx][1]
        score=1 if value<.98 else -1 if value>1.02 else 0
        why=f'VX1/VX2 {value:.3f}; front-month contango {1/value-1:+.1%}'
        if not dense(series,idx,8,15):
            return score,why+'; insufficient momentum history','UNKNOWN'
        change=average(series,idx,3)-average(series,idx-5,3)
        return score,why+f'; 5-session momentum (3-day averages) {change:+.3f}',momentum(change,.03)
    if not dense(series,idx,25,42):
        return None,'Insufficient dense daily history (25 observations within 42 days)','UNKNOWN'
    d=series[idx][0]; v=series[idx][1]; base=series[idx-20][1]
    avg=average(series,idx,5); prev=average(series,idx-20,5)
    ch=relative(avg,prev); change=avg-prev
    if kind=='oil':
        if not dense(series,idx,200,310): return None,'Need 200 daily observations','UNKNOWN'
        dist=relative(avg,average(series,idx,200))
        s=-1 if (dist>.10 and ch>.05) or ch>.15 else 1 if dist<=.05 and -.15<=ch<=.05 else 0
        recent_ch=relative(avg,average(series,idx-10,5))
        why=f'5-day price vs MA200 {dist:+.1%}; 20-session {ch:+.1%}; 10-session {recent_ch:+.1%}'
        trend=momentum(recent_ch,.03)
        if ch<-.15: why+='; sharp monthly decline (possible demand shock)'
    elif kind=='yield':
        if not dense(series,idx,252,390): return None,'Need 252 daily observations','UNKNOWN'
        normal=sorted(v for _,v in series[idx-251:idx+1]); med=(normal[125]+normal[126])/2
        high=avg>med+.25 or avg>=4.5
        s=-1 if (high and change>.10) or change>.25 else 1 if not high and change<=.05 else 0
        why=f'5-day yield {avg:.2f}%; 1Y median {med:.2f}%; 20-session change {change*100:+.0f} bp'
        if high: why+='; elevated yields'
        trend=momentum(change,.05)
    elif kind=='hy':
        s=-1 if avg>=5 or change>.25 else 1 if avg<4 and change<=.10 else 0
        why=f'5-day spread {avg:.2f}%; 20-session change {change*100:+.0f} bp'
        trend=momentum(change,.10)
    else:
        dates,vals=aux.get('benchmark',([],[])); j=bisect_right(dates,d)-1
        def valid_benchmark(ds,j):
            return j>=20 and (date.fromisoformat(d)-date.fromisoformat(ds[j])).days<=7 and (date.fromisoformat(ds[j])-date.fromisoformat(ds[j-20])).days<=35
        if not valid_benchmark(dates,j):
            dates,vals=aux.get('benchmark_alt',([],[])); j=bisect_right(dates,d)-1
        if not valid_benchmark(dates,j):
            return None,'Missing dense aligned equity benchmark','UNKNOWN'
        market=relative(vals[j],vals[j-20])
        if kind=='proxy':
            rsp=aux.get('rsp',{}); a=rsp.get(d); z=rsp.get(series[idx-20][0])
            if a is None or z is None or not z: return None,'Missing aligned RSP closes','UNKNOWN'
            absolute=relative(a,z); rel=relative(v,base)
            s=1 if absolute>.01 and rel>.005 else -1 if absolute<-.01 and rel<-.005 else 0
            why=f'20-session RSP {absolute:+.1%}; RSP/SPY {rel:+.1%}'
            trend=momentum(rel,.005,True)
        else:
            span=max(max(v for _,v in series[idx-20:idx+1])-min(v for _,v in series[idx-20:idx+1]),1)
            rel=(v-base)/span
            s=1 if rel>.10 and market>.01 else -1 if rel<-.10 and market<-.01 else 0
            why=f'20-session A/D {rel:+.0%} of range; index {market:+.1%}'
            trend=momentum(rel,.10,True)
        if trend=='IMPROVING' and market<0: why+='; positive divergence'
    return s,why,trend

def candidate_from(detail):
    vals=[x['score'] for x in detail.values() if x['score'] is not None]
    on=vals.count(1); off=vals.count(-1); coverage=len(vals)
    stress=detail.get('vix',{}).get('score')==-1 and detail.get('hy',{}).get('score')==-1
    hy=detail.get('hy',{}).get('score'); vix=detail.get('vix',{}).get('score')
    # Credit Veto. Missing HY is a separately identified reduced-confidence mode.
    green=vix==1 and (hy==1 or hy is None) and on>=3 and off<=1
    candidate=-1 if stress else None if coverage<4 else -1 if off>=3 and off-on>=2 else 1 if green else 0
    return candidate,coverage,on,off,stress

class RegimeFilter:
    """No lookahead. Directional switches need 5 confirmations, neutral switches need 10, and normal dwell is 10 observed weekdays.
    Dual credit/volatility stress overrides immediately; missing coverage clears the state."""
    def __init__(self):
        self.state=0; self.since=None; self.last_switch=None; self.pending=None; self.streak=0; self.i=-1
    def update(self,day,candidate,stress=False):
        self.i+=1
        if stress:
            if self.state!=-1 or self.since is None: self.state=-1; self.since=day; self.last_switch=self.i
            self.pending=None; self.streak=0
            return self.state
        if candidate is None:
            self.state=0; self.since=None; self.last_switch=None; self.pending=None; self.streak=0
            return self.state
        if self.since is None: self.since=day
        if candidate==self.state:
            self.pending=None; self.streak=0
            return self.state
        if candidate==self.pending: self.streak+=1
        else: self.pending=candidate; self.streak=1
        required=10 if candidate==0 else 5
        if self.streak>=required and (self.last_switch is None or self.i-self.last_switch>=10):
            self.state=candidate; self.since=day; self.last_switch=self.i; self.pending=None; self.streak=0
        return self.state

def aggregate_momentum(detail):
    values=[x.get('momentum','UNKNOWN') for x in detail.values()]
    good=values.count('IMPROVING'); bad=values.count('DETERIORATING')
    known=len(values)-values.count('UNKNOWN')
    if known<3: return 'UNKNOWN'
    if good>=3 and good-bad>=2: return 'IMPROVING'
    if bad>=3 and bad-good>=2: return 'DETERIORATING'
    return 'STABLE' if values.count('STABLE')==known else 'MIXED'

META={
 'oil':{'title':'Brent crude','unit':'USD/bbl','source':'FRED · DCOILBRENTEU (spot)','url':'https://tradingeconomics.com/commodity/brent-crude-oil'},
 'yield':{'title':'US 2-year yield','unit':'%','source':'FRED · DGS2','url':'https://www.cnbc.com/quotes/US2Y'},
 'vix':{'title':'VIX futures term structure','unit':'ratio','source':'Cboe · VX1 / VX2 settlements','url':'https://www.vixcentral.com/'},
 'hy':{'title':'High-yield spreads','unit':'%','source':'FRED · BAMLH0A0HYM2','url':'https://fred.stlouisfed.org/series/BAMLH0A0HYM2'},
 'breadth':{'title':'Market breadth','unit':'ratio','source':'RSP / SPY · breadth proxy','url':'https://www.marketinout.com/chart/market.php?breadth=advance-decline-line'}
}
RULES={
 'oil':['Price ≤5% above MA200; 20-session change −15% to +5%.','Mixed, expensive but easing, or possible demand shock.','Price >10% above MA200 and rising >5%, or a >15% surge.'],
 'yield':['5-day yield <4.5%, ≤1Y median +25 bp, and 20-session rise ≤5 bp.','Elevated but easing/stable yields, or mixed signals.','Elevated yields rising >10 bp, or any rise >25 bp over 20 sessions.'],
 'vix':['VX1/VX2 <0.98 (contango).','VX1/VX2 between 0.98 and 1.02 inclusive.','VX1/VX2 >1.02 (backwardation).'],
 'hy':['5-day spread <4%, widening ≤10 bp over 20 sessions.','Intermediate spreads or mixed conditions.','5-day spread ≥5%, or widening >25 bp over 20 sessions.'],
 'proxy':['RSP rises >1% and RSP/SPY rises >0.5% over 20 sessions.','Mixed; includes positive divergence in a falling market.','RSP falls >1% and RSP/SPY falls >0.5%.'],
 'adline':['A/D rises >10% of its 21-session range and index rises >1%.','Mixed; includes positive divergence in a falling market.','A/D falls >10% of its range and index falls >1%.'],
 'sp500':['Above MA200 with positive 20-session return.','Mixed trend.','Below MA200 with negative 20-session return.'],
 'dxy':['Below MA200 with >1% 20-session decline.','Mixed trend.','Above MA200 with >1% 20-session rise.'],
 'regime':['VIX and HY positive, ≥3 positive votes, ≤1 negative, ≥4 available. Without HY: VIX positive and ≥3 of 4 positive; provisional only.','Mixed votes, credit veto, or awaiting confirmation.','≥3 negative votes and net ≤−2, or BOTH VIX and HY negative (immediate override).']
}
NOTES={
 'oil':'Brent spot. Momentum: 10-session change in five-day averages; falling >3% improves inflation pressure, rising >3% deteriorates. A >15% monthly fall remains a potential demand warning in Condition, not automatic negative Momentum.',
 'yield':'4.5% cap and 1Y median are heuristics, not neutral Fed rate estimates. Momentum: ±5 bp. Falling yields can also signal recession.',
 'vix':'Nearest two unexpired monthly VIX futures, daily Cboe settlements; spot VIX is context only. Momentum: change in three-session average ratio over five sessions, ±0.03. Historical futures coverage starts in 2014; no spot proxy fallback.',
 'hy':'Momentum: narrowing >10 bp improves, widening >10 bp deteriorates. FRED limits ICE OAS history to three years; missing periods are excluded, not imputed.',
 'proxy':'Relative performance proxy, not actual A/D line. Momentum: RSP/SPY change ±0.5%.',
 'adline':'Actual A/D line requires authorized daily data. Momentum threshold: 10% of its 21-session range.',
 'sp500':'Context only; no vote. Drawdown from highest stored close, not necessarily all-time high. Momentum follows 20-session return ±1%.',
 'dxy':'Context only; no vote. Dollar strength can tighten conditions, but is not always bearish. Momentum is direction of dollar pressure.',
 'regime':'Credit Veto: 5 confirmations into Risk On/Off, 10 into Unclear, 10 observed weekdays of dwell; dual stress overrides immediately. Four-factor history without HY is provisional and resets on coverage change. Historical observation-date backtest, not point-in-time; thresholds not independently validated.'
}

def context_chart(rows,kind):
    high=None; total=0.; history={}
    for i,(d,v) in enumerate(rows):
        high=v if high is None else max(high,v)
        total+=v
        if i>=200: total-=rows[i-200][1]
        avg=total/200 if dense(rows,i,200,310) else None
        change=relative(v,rows[i-20][1]) if dense(rows,i,21,35) else None
        dd=relative(v,high)
        parts=[]
        if change is not None: parts.append(f'20-session return {change:+.1%}')
        if kind=='sp500': parts.append(f'Drawdown {dd:.1%} from stored high')
        if avg is not None: parts.append('Above MA200' if v>avg else 'Below MA200' if v<avg else 'At MA200')
        score=None
        if avg is not None and change is not None:
            score=(1 if v>avg and change>0 else -1 if v<avg and change<0 else 0) if kind=='sp500' else (1 if v<avg and change<-.01 else -1 if v>avg and change>.01 else 0)
        trend='UNKNOWN' if change is None else momentum(change,.01,kind=='sp500')
        history[d]={'score':score,'reason':'; '.join(parts) or 'Insufficient dense daily history','momentum':trend}
    if not rows:
        current={'score':None,'reason':'No data available','date':None,'value':None,'momentum':'UNKNOWN'}
    else:
        d,v=rows[-1]; current=dict(history[d],date=d,value=v)
        if (date.today()-date.fromisoformat(d)).days>7: current.update(score=None,reason='Stale observation (>7 days)',momentum='UNKNOWN')
    return current,history

def compute(raw):
    actual=bool(raw.get('adline')); bkind='adline' if actual else 'proxy'
    series={'oil':raw.get('oil',[]),'yield':raw.get('yield',[]),'vix':raw.get('vx_curve',[]),'hy':raw.get('hy',[]),'breadth':raw.get('adline',[]) if actual else ratio(raw.get('rsp',[]),raw.get('spy',[]))}
    # Use SPY before the S&P 500 series is available; never splice price levels.
    benchmark=raw.get('sp500') or raw.get('spy',[])
    aux={'benchmark':([x[0] for x in benchmark],[x[1] for x in benchmark]),'benchmark_alt':([x[0] for x in raw.get('spy',[])],[x[1] for x in raw.get('spy',[])]),'vix':dict(raw.get('vix',[])),'rsp':dict(raw.get('rsp',[]))}
    rules={k:RULES[bkind if k=='breadth' else k] for k in series}
    notes={k:NOTES[bkind if k=='breadth' else k] for k in series}
    history={}
    for k,arr in series.items():
        hist={}
        for i,(d,v) in enumerate(arr):
            score,why,trend=signal_details(arr,i,bkind if k=='breadth' else k,aux)
            hist[d]={'score':score,'reason':why,'momentum':trend}
        history[k]=hist
    dates=sorted({x[0] for arr in series.values() for x in arr if date.fromisoformat(x[0]).weekday()<5})
    indices={k:([x[0] for x in arr],arr) for k,arr in series.items()}
    regimes=[]; detail={}; filt=RegimeFilter(); previous_reduced=None
    for d in dates:
        detail={}
        for k,(ds,arr) in indices.items():
            idx=bisect_right(ds,d)-1; obs=arr[idx] if idx>=0 else None
            if obs is None: item={'score':None,'reason':'No data','momentum':'UNKNOWN'}
            elif (date.fromisoformat(d)-date.fromisoformat(obs[0])).days>7: item={'score':None,'reason':'Stale observation','momentum':'UNKNOWN'}
            else: item=dict(history[k][obs[0]])
            detail[k]=dict(item,date=obs[0] if obs else None,value=obs[1] if obs else None)
        candidate,coverage,on,off,stress=candidate_from(detail)
        reduced=detail['hy']['score'] is None
        # A full-credit regime must not inherit a provisional green signal, or vice versa.
        if previous_reduced is not None and reduced!=previous_reduced:
            filt=RegimeFilter()
        previous_reduced=reduced
        state=filt.update(d,candidate,stress)
        regimes.append([d,state,coverage,on,off,candidate,filt.since,filt.streak,aggregate_momentum(detail),stress,reduced])
    meta={k:dict(v) for k,v in META.items()}
    if actual: meta['breadth'].update(source='Configured A/D Line CSV',unit='net advances')
    current={k:dict(v) for k,v in detail.items()}
    for k in meta:
        if k not in current: current[k]={'score':None,'reason':'No data','date':None,'value':None,'momentum':'UNKNOWN'}
        elif current[k]['date'] and (date.today()-date.fromisoformat(current[k]['date'])).days>7: current[k].update(score=None,reason='Stale observation (>7 days)',momentum='UNKNOWN')
    candidate,coverage,on,off,stress=candidate_from(current)
    reduced=current['hy']['score'] is None
    regime=-1 if stress else filt.state if coverage>=4 and reduced==previous_reduced else 0
    macro_momentum=aggregate_momentum(current)
    since=filt.since if (coverage>=4 and reduced==previous_reduced) or stress else None
    vix=raw.get('vix',[])
    spot={'date':vix[-1][0],'value':vix[-1][1]} if vix else None
    if spot: spot['stale']=(date.today()-date.fromisoformat(spot['date'])).days>7
    for k,title,source,url in [
        ('sp500','S&P 500','FRED · SP500','https://fred.stlouisfed.org/series/SP500'),
        ('dxy','US Dollar Index (DXY)','Yahoo Finance · DX-Y.NYB','https://finance.yahoo.com/quote/DX-Y.NYB/')]:
        arr=raw.get(k,[]); series[k]=arr
        meta[k]={'title':title,'unit':'index','source':source,'url':url,'context':True}
        current[k],history[k]=context_chart(arr,k)
        rules[k]=RULES[k]; notes[k]=NOTES[k]
    rules['regime']=RULES['regime']; notes['regime']=NOTES['regime']
    return {'series':series,'benchmark':benchmark,'regimes':regimes,'current':current,'meta':meta,'verdict':regime,'coverage':coverage,'on':on,'off':off,'actual_breadth':actual,'vix_spot':spot,'rules':rules,'notes':notes,'history':history,'momentum':macro_momentum,'candidate':candidate,'regime_since':since,'confirmation':filt.streak,'confirmation_required':10 if filt.pending==0 else 5,'stress_override':stress,'hy_missing':reduced,'model':'Credit Veto'}

def due_day(instant=None):
    local=(instant or datetime.now(timezone.utc)).astimezone(NY)
    return (local.date() - timedelta(days=int(local.hour<1))).isoformat()

def retry_delay(attempts):
    return RETRY_MINUTES[min(max(attempts-1,0),len(RETRY_MINUTES)-1)]

def read_daily_status(day=None):
    day=day or due_day()
    with connect() as c:
        row=c.execute(sql('SELECT started, finished, errors FROM daily_sync WHERE day=?'),(day,)).fetchone()
        info=c.execute(sql('SELECT attempts,next_retry FROM daily_retry WHERE day=?'),(day,)).fetchone()
        last=c.execute("SELECT MAX(finished) FROM daily_sync WHERE day NOT LIKE 'bootstrap-%' AND errors='{}'").fetchone()[0]
        partial=c.execute('SELECT MAX(updated) FROM sync_status').fetchone()[0]
    errors=json.loads(row[2]) if row else {}
    state='pending' if not row else 'running' if not row[1] else 'retry_wait' if errors else 'done'
    return {'day':day,'state':state,'started':row[0] if row else None,'finished':row[1] if row else None,
            'errors':errors,'last_success':last,'last_partial_success':partial,'attempts':info[0] if info else 0,
            'next_retry':info[1] if info and state=='retry_wait' else None}

def claim_daily(day, instant=None):
    instant=instant or datetime.now(timezone.utc)
    started=instant.isoformat(timespec='seconds')
    cutoff=(instant-timedelta(minutes=LEASE_MINUTES)).isoformat(timespec='seconds')
    with connect() as c:
        cur=c.execute(sql("""INSERT INTO daily_sync(day,started,errors) VALUES (?,?,'{}')
            ON CONFLICT(day) DO UPDATE SET started=excluded.started,finished=NULL
            WHERE (daily_sync.finished IS NULL AND daily_sync.started<?)
               OR (daily_sync.finished IS NOT NULL AND daily_sync.errors<>'{}'
                   AND NOT EXISTS (SELECT 1 FROM daily_retry WHERE day=excluded.day AND next_retry>?))"""),
            (day,started,cutoff,started))
        if cur.rowcount!=1: return None
        c.execute(sql('INSERT INTO daily_retry(day,attempts,next_retry) VALUES (?,1,NULL) ON CONFLICT(day) DO UPDATE SET attempts=daily_retry.attempts+1,next_retry=NULL'),(day,))
        attempts=c.execute(sql('SELECT attempts FROM daily_retry WHERE day=?'),(day,)).fetchone()[0]
        errors=json.loads(c.execute(sql('SELECT errors FROM daily_sync WHERE day=?'),(day,)).fetchone()[0])
    return started,attempts,errors

def finish_daily(day,started,attempts,errors,instant=None):
    instant=instant or datetime.now(timezone.utc)
    finished=instant.isoformat(timespec='seconds')
    next_retry=(instant+timedelta(minutes=retry_delay(attempts))).isoformat(timespec='seconds') if errors else None
    def write():
        with connect() as c:
            cur=c.execute(sql('UPDATE daily_sync SET finished=?,errors=? WHERE day=? AND started=?'),(finished,json.dumps(errors),day,started))
            if cur.rowcount!=1: return False
            c.execute(sql('UPDATE daily_retry SET next_retry=? WHERE day=?'),(next_retry,day))
        return True
    return retry(write)

def run_daily():
    day=due_day()
    claim=claim_daily(day)
    if claim is None: return read_daily_status(day)['state']=='done'
    started,attempts,previous=claim
    # A failed source is retried independently; after an interrupted initial
    # attempt replay all jobs. Never consider partial success a completed day.
    only=set(previous) if previous and 'sync' not in previous else None
    try: errors=sync(only)
    except Exception as exc: errors={'sync':type(exc).__name__}
    if not finish_daily(day,started,attempts,errors): return False
    return not errors


class Handler(BaseHTTPRequestHandler):
    def reply(self,body,ctype,status=200):
        self.send_response(status);self.send_header('Content-Type',ctype);self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
    def authorized(self):
        password=os.getenv('DASHBOARD_PASSWORD')
        if not password: return True
        expected='Basic '+base64.b64encode(('macro:'+password).encode()).decode()
        supplied=self.headers.get('Authorization','')
        if hmac.compare_digest(supplied.encode(),expected.encode()): return True
        self.send_response(401);self.send_header('WWW-Authenticate','Basic realm="Macro Regime"');self.send_header('Content-Length','0');self.end_headers()
        return False
    def do_GET(self):
        path=urllib.parse.urlparse(self.path).path
        if path=='/health': return self.reply(b'ok','text/plain')
        if path=='/health/daily-sync':
            try: return self.reply(json.dumps(read_daily_status()).encode(),'application/json')
            except Exception: return self.reply(b'{"state":"unavailable"}','application/json',503)
        if not self.authorized(): return
        if path=='/': return self.reply((ROOT/'index.html').read_bytes(),'text/html; charset=utf-8')
        if path=='/api/data':
            global LAST_PAYLOAD
            try:
                raw,updated=load(); payload=compute(raw); daily=read_daily_status()
                payload.update(sync=dict(daily,running=daily['state']=='running',last_attempt=daily['started'],db_unavailable=False),updated=updated)
                body=json.dumps(payload,allow_nan=False).encode()
                LAST_PAYLOAD=payload
                return self.reply(body,'application/json')
            except Exception as e:
                if LAST_PAYLOAD is not None:
                    cached=dict(LAST_PAYLOAD,sync=dict(LAST_PAYLOAD['sync'],running=False,db_unavailable=True,state='unavailable'))
                    return self.reply(json.dumps(cached,allow_nan=False).encode(),'application/json')
                return self.reply(json.dumps({'error':type(e).__name__}).encode(),'application/json',503)
        return self.reply(b'Not found','text/plain',404)
    def do_POST(self):
        if not self.authorized(): return
        return self.reply(b'Not found','text/plain',404)

def bootstrap_dxy():
    # Versioned one-time repair for sparse ETF and DXY history.
    key='bootstrap-daily-history-v2'
    with connect() as c:
        claim=c.execute(sql("INSERT INTO daily_sync(day,started,errors) VALUES (?,?,'{}') ON CONFLICT(day) DO NOTHING"),(key,now()))
        if claim.rowcount!=1: return
    errors={}
    for name,job in [('rsp',lambda:etf('rsp','rsp')),('spy',lambda:etf('spy','spy')),('dxy',dollar_index)]:
        try: job()
        except Exception as exc: errors[name]=type(exc).__name__
    with connect() as c:
        c.execute(sql('UPDATE daily_sync SET finished=?,errors=? WHERE day=?'),(now(),json.dumps(errors),key))
    print('Daily history repair:',json.dumps(errors),flush=True)

def scheduler():
    completed=None
    bootstrapped=False
    vx_bootstrapped=False
    initialized=False
    while True:
        try:
            if not initialized:
                init()
                initialized=True
            # Deployments after today's completed sync still need the new feed.
            if not vx_bootstrapped:
                with connect() as c:
                    missing=c.execute("SELECT MAX(day) FROM observations WHERE series='vx_curve'").fetchone()[0] is None
                if missing:
                    errors=sync({'vx_curve'})
                    print('VX curve bootstrap:',json.dumps(errors),flush=True)
                vx_bootstrapped=True
            day=due_day()
            if completed!=day and run_daily():
                completed=day
            if not bootstrapped:
                bootstrap_dxy()
                bootstrapped=True
        except Exception as e:
            print('Daily scheduler:',type(e).__name__,flush=True)
        time.sleep(60)

if __name__=='__main__':
    if (os.getenv('RENDER') or '--sync-only' in sys.argv) and not DB:
        raise SystemExit('DATABASE_URL required for persistent hosted storage')
    if '--sync-only' in sys.argv:
        init()
        sync(); print(json.dumps(STATE))
        sys.exit(1 if STATE['errors'] else 0)
    threading.Thread(target=scheduler,daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','8000'))),Handler).serve_forever()
