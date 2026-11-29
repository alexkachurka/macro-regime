"""Macro regime dashboard. Python 3.11+, optional PostgreSQL."""
import csv, io, json, math, os, sqlite3, threading, time, urllib.request, urllib.parse, sys, base64, hmac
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
FRED = {'oil':'DCOILBRENTEU','yield':'DGS2','vix':'VIXCLS','vix3m':'VXVCLS','hy':'BAMLH0A0HYM2','sp500':'SP500'}
START = '2000-01-01'
LOCK = threading.Lock()
NY = ZoneInfo('America/New_York')
STATE = {'running':False,'last_attempt':None,'errors':{},'last_success':None}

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

def persist(key, rows):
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

def etf(key,ticker):
    url='https://stooq.com/q/d/l/?'+urllib.parse.urlencode({'s':ticker+'.us','i':'d','d1':'20000101','d2':date.today().strftime('%Y%m%d')})
    try:
        rows=parse_csv(fetch(url),['close'])
        if len(rows)<100: raise ValueError('Insufficient Stooq history')
    except Exception:
        q='https://query1.finance.yahoo.com/v8/finance/chart/'+ticker.upper()+'?range=max&interval=1d'
        obj=json.loads(fetch(q))['chart']['result'][0]
        values=obj['indicators']['quote'][0]['close']
        rows=[(datetime.fromtimestamp(t,timezone.utc).date().isoformat(),float(v)) for t,v in zip(obj['timestamp'],values) if v is not None and math.isfinite(v)]
    persist(key,rows)

def dollar_index():
    # Actual ICE USD index, not futures or a trade-weighted dollar proxy.
    for host in ('query1.finance.yahoo.com','query2.finance.yahoo.com'):
        try:
            url='https://'+host+'/v8/finance/chart/DX-Y.NYB?range=max&interval=1d'
            obj=json.loads(fetch(url))['chart']['result'][0]
            values=obj['indicators']['quote'][0]['close']
            rows=[(datetime.fromtimestamp(ts,timezone.utc).date().isoformat(),float(v))
                  for ts,v in zip(obj['timestamp'],values) if v is not None and math.isfinite(v)
                  and datetime.fromtimestamp(ts,timezone.utc).date().isoformat()>=START]
            if len(rows)<100: raise ValueError('Insufficient DXY history')
            persist('dxy',rows)
            return
        except Exception:
            continue
    raise RuntimeError('DXY source unavailable')

def actual_breadth():
    url=os.getenv('BREADTH_CSV_URL'); path=os.getenv('BREADTH_CSV_PATH')
    if not url and not path: return
    text=fetch(url) if url else Path(path).read_text(encoding='utf-8-sig')
    persist('adline',parse_csv(text,['value','adline','ad_line','advance_decline_line','close']))

def sync():
    if not LOCK.acquire(blocking=False): return
    STATE.update(running=True,last_attempt=now())
    jobs={k:(fred,k,v) for k,v in FRED.items()}
    jobs.update(rsp=(etf,'rsp','rsp'),spy=(etf,'spy','spy'),dxy=(dollar_index,))
    if os.getenv('BREADTH_CSV_URL') or os.getenv('BREADTH_CSV_PATH'): jobs['adline']=(actual_breadth,)
    errors={}
    def task(k,job):
        try: job[0](*job[1:])
        except Exception as e:
            # Do not expose connection strings, API keys or feed credentials.
            return k,type(e).__name__
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for f in [ex.submit(task,k,j) for k,j in jobs.items()]:
                e=f.result()
                if e: errors[e[0]]=e[1]
        STATE.update(errors=errors,last_success=now() if len(errors)<len(jobs) else STATE['last_success'])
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

def signals(series, idx, kind, benchmark=None):
    if idx<20: return None,'Insufficient history (20 sessions required)'
    v=[x[1] for x in series[idx-20:idx+1]]; current=v[-1]; change=current-v[-11]
    if kind=='oil':
        ch=change/abs(v[-11]) if v[-11] else 0; high=max(v[-5:])>max(v[:-5])*1.003
        score=-1 if high and ch>.015 else 1 if not high and ch<-.015 else 0
        why=f'10-session change {ch:+.1%}; '+('recent new high' if high else 'no recent new high')
    elif kind=='yield':
        high=max(v[-5:])>max(v[:-5])+.02
        score=-1 if high and change>.05 else 1 if not high and change<-.05 else 0
        why=f'10-session change {change*100:+.0f} bp; '+('recent new high' if high else 'no recent new high')
    elif kind=='vix':
        score=-1 if (current>1 and change>=-.015) or (current>.95 and change>.05) else 1 if (current<=1 and change<=.02) or change<-.04 else 0
        why=f'30D/3M {current:.3f}; 10-session change {change:+.3f}'
    elif kind=='hy':
        score=-1 if change>.10 else 1 if change<-.10 else 0
        why=f'10-session spread change {change*100:+.0f} bp'
    else:
        if not benchmark: return None,'Missing equity benchmark'
        dates,vals=benchmark; d=series[idx][0]; j=bisect_right(dates,d)-1
        if j<10 or (date.fromisoformat(d)-date.fromisoformat(dates[j])).days>7: return None,'Missing aligned equity benchmark'
        market=vals[j]/vals[j-10]-1 if vals[j-10] else 0
        if kind=='proxy':
            ch=change/abs(v[-11]) if v[-11] else 0; threshold=.003
            score=-1 if ch<-threshold else 1 if ch>threshold else 0
            why=f'RSP/SPY {ch:+.1%}; index {market:+.1%} over 10 sessions'
        else:
            scale=max(max(v)-min(v),1); ch=change/scale; threshold=.05
            score=-1 if ch<-threshold else 1 if ch>threshold else 0
            why=f'A/D change {change:+,.0f}; index {market:+.1%} over 10 sessions'
        if score==1 and market<0: why+='; positive divergence'
    return score,why

META={
 'oil':{'title':'Brent crude','unit':'USD/bbl','source':'FRED · DCOILBRENTEU (spot)','url':'https://tradingeconomics.com/commodity/brent-crude-oil'},
 'yield':{'title':'US 2-year yield','unit':'%','source':'FRED · DGS2','url':'https://www.cnbc.com/quotes/US2Y'},
 'vix':{'title':'VIX term structure','unit':'ratio','source':'FRED · VIX / VIX3M (proxy)','url':'https://www.vixcentral.com/'},
 'hy':{'title':'High-yield spreads','unit':'%','source':'FRED · BAMLH0A0HYM2','url':'https://fred.stlouisfed.org/series/BAMLH0A0HYM2'},
 'breadth':{'title':'Market breadth','unit':'ratio','source':'RSP / SPY · breadth proxy','url':'https://www.marketinout.com/chart/market.php?breadth=advance-decline-line'}
}
def chart_thresholds(series, kind):
    """Historical decision references, computed without future observations."""
    if kind=='vix':
        return [{'label':'Inversion 1.00','color':'flat','rows':[[d,1.0] for d,v in series]}]
    if kind not in ('oil','yield','hy','proxy','adline'):
        return []
    lower,upper=[],[]
    for i in range(20,len(series)):
        d,v=series[i]
        base=series[i-10][1]
        if kind=='oil': delta=abs(base)*.015
        elif kind=='yield': delta=.05
        elif kind=='hy': delta=.10
        elif kind=='proxy': delta=abs(base)*.003
        else:
            window=[r[1] for r in series[i-20:i+1]]
            delta=.05*max(max(window)-min(window),1)
        lower.append([d,base-delta]); upper.append([d,base+delta])
    positive_above=kind in ('proxy','adline')
    return [{'label':'Risk-on change threshold','color':'on','rows':upper if positive_above else lower},
            {'label':'Risk-off change threshold','color':'off','rows':lower if positive_above else upper}]

RULES={
 'oil':'Risk off: 10-session rise >1.5% AND a recent high (last five-session max > previous 16-session max by 0.3%). Risk on: decline >1.5% AND no such high. Otherwise neutral. Brent spot, not futures.',
 'yield':'Risk off: 10-session rise >5 bp AND a recent high (last five-session max > previous 16-session max by 2 bp). Risk on: decline >5 bp AND no such high. Otherwise neutral. 2Y yield proxies Fed expectations.',
 'vix':'Risk off first: ratio >1 and 10-session change ≥−0.015, OR ratio >0.95 and change >0.05. Otherwise risk on if ratio ≤1 and change ≤0.02, OR change <−0.04. Otherwise neutral. 1.00 marks inversion. VIX/VIX3M is a spot implied-volatility tenor proxy, not the VIX futures curve. Latest daily VIX close is context only.',
 'hy':'Risk on: high-yield option-adjusted spread narrows >10 bp over 10 sessions. Risk off: widens >10 bp. Otherwise neutral. Widening indicates increasing credit stress.',
 'proxy':'Risk on: RSP/SPY rises >0.3% over 10 sessions. Risk off: falls >0.3%. Otherwise neutral. Positive divergence means breadth improves while the benchmark falls. Equal-weight/cap-weight relative performance is a proxy, NOT an actual advance/decline line.',
 'adline':'Risk on: A/D line rises by >5% of its 21-session range over 10 sessions. Risk off: falls by >5% of that range. Otherwise neutral. Positive divergence means breadth improves while the benchmark falls.',
 'sp500':'Context only; no regime vote. Shows price index, 10-session return, drawdown from the highest close in available stored history and 200-session moving average. Above/below the average describes trend, not a buy/sell rule. FRED supplies roughly 10 years of daily history; drawdown is not necessarily from the all-time high.',
 'dxy':'Context only; no regime vote. Shows ICE US Dollar Index, 10-session return and 200-session moving average. A stronger dollar can tighten global financial conditions, but there is no universal bullish/bearish threshold. Yahoo daily close; source availability may limit history.',
 'regime':'Five equally weighted votes. Risk on requires at least four available signals, at least three positive votes and net score ≥2; risk off is symmetric. Otherwise unclear. Data older than seven calendar days and insufficient history are excluded. Historical observation-date signals use revised data and are not a point-in-time backtest or validated predictive model. S&P 500 and DXY are context only.'
}

def context_chart(rows,kind):
    high=None; total=0.; ma=[]; history={}
    for i,(d,v) in enumerate(rows):
        high=v if high is None else max(high,v)
        total+=v
        if i>=200: total-=rows[i-200][1]
        avg=total/200 if i>=199 else None
        if avg is not None: ma.append([d,avg])
        change=v/rows[i-10][1]-1 if i>=10 and rows[i-10][1] else None
        dd=v/high-1 if high else None
        parts=[]
        if change is not None: parts.append(f'10-session return {change:+.1%}')
        if kind=='sp500' and dd is not None: parts.append(f'Drawdown {dd:.1%} from stored high')
        if avg is not None: parts.append('Above 200-session MA' if v>avg else 'Below 200-session MA' if v<avg else 'At 200-session MA')
        history[d]={'score':None,'reason':'; '.join(parts) or 'Insufficient history for trend'}
    if not rows:
        current={'score':None,'reason':'No data available','date':None,'value':None}
    else:
        d,v=rows[-1]; current=dict(history[d],date=d,value=v)
        if (date.today()-date.fromisoformat(d)).days>7: current['reason']='Stale observation (>7 days); '+current['reason']
    return current,history,[{'label':'200-session MA','color':'flat','rows':ma}]

def compute(raw):
    actual=bool(raw.get('adline')); bkind='adline' if actual else 'proxy'
    series={'oil':raw.get('oil',[]),'yield':raw.get('yield',[]),'vix':ratio(raw.get('vix',[]),raw.get('vix3m',[])),'hy':raw.get('hy',[]),'breadth':raw.get('adline',[]) if actual else ratio(raw.get('rsp',[]),raw.get('spy',[]))}
    benchmark=raw.get('sp500') or raw.get('spy',[]); bm=([x[0] for x in benchmark],[x[1] for x in benchmark])
    dates=sorted({x[0] for arr in series.values() for x in arr}); indices={k:([x[0] for x in arr],arr) for k,arr in series.items()}
    regimes=[]; detail={}
    for d in dates:
        detail={}
        for k,(ds,arr) in indices.items():
            idx=bisect_right(ds,d)-1; obs=arr[idx] if idx>=0 else None
            if obs is None: score,why=None,'No data'
            elif (date.fromisoformat(d)-date.fromisoformat(obs[0])).days>7: score,why=None,'Stale observation'
            else: score,why=signals(arr,idx,bkind if k=='breadth' else k,bm)
            detail[k]={'score':score,'reason':why,'date':obs[0] if obs else None,'value':obs[1] if obs else None}
        values=[x['score'] for x in detail.values() if x['score'] is not None]; on=values.count(1); off=values.count(-1)
        regime=1 if len(values)>=4 and on>=3 and on-off>=2 else -1 if len(values)>=4 and off>=3 and off-on>=2 else 0
        regimes.append([d,regime,len(values),on,off])
    meta={k:dict(v) for k,v in META.items()}
    if actual: meta['breadth'].update(source='Configured A/D Line CSV',unit='net advances')
    current={k:dict(v) for k,v in detail.items()}
    for k in meta:
        if k not in current: current[k]={'score':None,'reason':'No data','date':None,'value':None}
        elif current[k]['date'] and (date.today()-date.fromisoformat(current[k]['date'])).days>7: current[k].update(score=None,reason='Stale observation (>7 days)')
    vals=[x['score'] for x in current.values() if x['score'] is not None]; on=vals.count(1);off=vals.count(-1)
    regime=1 if len(vals)>=4 and on>=3 and on-off>=2 else -1 if len(vals)>=4 and off>=3 and off-on>=2 else 0
    vix=raw.get('vix',[])
    spot={'date':vix[-1][0],'value':vix[-1][1]} if vix else None
    if spot:
        spot['stale']=(date.today()-date.fromisoformat(spot['date'])).days>7
    thresholds={k:chart_thresholds(arr,bkind if k=='breadth' else k) for k,arr in series.items()}
    rules={k:RULES[bkind if k=='breadth' else k] for k in series}
    history={}
    for k,arr in series.items():
        history[k]={}
        for i,(d,v) in enumerate(arr):
            s,why=signals(arr,i,bkind if k=='breadth' else k,bm)
            history[k][d]={'score':s,'reason':why}
    # Context is added only AFTER the five-vote regime calculation.
    for k,title,source,url in [
        ('sp500','S&P 500','FRED · SP500','https://fred.stlouisfed.org/series/SP500'),
        ('dxy','US Dollar Index (DXY)','Yahoo Finance · DX-Y.NYB','https://finance.yahoo.com/quote/DX-Y.NYB/')]:
        arr=raw.get(k,[])
        series[k]=arr
        meta[k]={'title':title,'unit':'index','source':source,'url':url,'context':True}
        current[k],history[k],thresholds[k]=context_chart(arr,k)
        rules[k]=RULES[k]
    rules['regime']=RULES['regime']
    return {'series':series,'benchmark':benchmark,'regimes':regimes,'current':current,'meta':meta,'verdict':regime,'coverage':len(vals),'on':on,'off':off,'actual_breadth':actual,'vix_spot':spot,'thresholds':thresholds,'rules':rules,'history':history}

def due_day(instant=None):
    local=(instant or datetime.now(timezone.utc)).astimezone(NY)
    return (local.date() - timedelta(days=int(local.hour<1))).isoformat()

def read_daily_status(day=None):
    day=day or due_day()
    with connect() as c:
        row=c.execute(sql('SELECT started, finished, errors FROM daily_sync WHERE day=?'),(day,)).fetchone()
        last=c.execute("SELECT MAX(updated) FROM sync_status").fetchone()[0]
    return {'day':day,'state':'done' if row and row[1] else 'running' if row else 'pending',
            'started':row[0] if row else None,'finished':row[1] if row else None,
            'errors':json.loads(row[2]) if row else {},'last_success':last}

def run_daily():
    day=due_day()
    # Durable once-per-day claim. A process killed mid-sync may recover on a later
    # startup after a 20-minute lease; successful/finished attempts never repeat.
    cutoff=(datetime.now(timezone.utc)-timedelta(minutes=20)).isoformat(timespec='seconds')
    started=now()
    with connect() as c:
        cur=c.execute(sql("INSERT INTO daily_sync(day,started,errors) VALUES (?,?,'{}') ON CONFLICT(day) DO UPDATE SET started=excluded.started WHERE daily_sync.finished IS NULL AND daily_sync.started<?"),(day,started,cutoff))
        claimed=cur.rowcount==1
    if not claimed: return read_daily_status(day)['state']=='done'
    errors={}
    try:
        sync()
        errors=dict(STATE['errors'])
    except Exception as e:
        errors={'sync':type(e).__name__}
    with connect() as c:
        c.execute(sql('UPDATE daily_sync SET finished=?,errors=? WHERE day=? AND started=?'),(now(),json.dumps(errors),day,started))
    return True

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
            try:
                raw,updated=load(); payload=compute(raw); daily=read_daily_status(); payload.update(sync={'running':daily['state']=='running','errors':daily['errors'],'last_success':daily['last_success'],'last_attempt':daily['started']},updated=updated)
                return self.reply(json.dumps(payload,allow_nan=False).encode(),'application/json')
            except Exception as e: return self.reply(json.dumps({'error':type(e).__name__}).encode(),'application/json',500)
        return self.reply(b'Not found','text/plain',404)
    def do_POST(self):
        if not self.authorized(): return
        return self.reply(b'Not found','text/plain',404)

def bootstrap_dxy():
    # One-time migration for an existing deployment after its daily sync.
    with connect() as c:
        if c.execute("SELECT 1 FROM observations WHERE series='dxy' LIMIT 1").fetchone(): return
        claim=c.execute(sql("INSERT INTO daily_sync(day,started,errors) VALUES (?,?,'{}') ON CONFLICT(day) DO NOTHING"),('bootstrap-dxy-v1',now()))
        if claim.rowcount!=1: return
    errors={}
    try: dollar_index()
    except Exception as exc: errors={'dxy':type(exc).__name__}
    with connect() as c:
        c.execute(sql('UPDATE daily_sync SET finished=?,errors=? WHERE day=?'),(now(),json.dumps(errors),'bootstrap-dxy-v1'))

def scheduler():
    completed=None
    bootstrapped=False
    while True:
        try:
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
    init()
    if '--sync-only' in sys.argv:
        sync(); print(json.dumps(STATE))
        sys.exit(1 if STATE['errors'] else 0)
    threading.Thread(target=scheduler,daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0',int(os.getenv('PORT','8000'))),Handler).serve_forever()
