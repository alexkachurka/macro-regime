import unittest
from datetime import date,timedelta
import main

class Tests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(main.parse_csv('observation_date,DGS2\n2020-01-01,.\n2020-01-02,2.3\n2020-01-03,NaN\n',['DGS2']), [('2020-01-02',2.3)])
    def test_ratio_alignment(self):
        self.assertEqual(main.ratio([['2020-01-01',20],['2020-01-02',30]],[['2020-01-02',10]]),[['2020-01-02',3]])
    def test_daily_cutoff(self):
        from datetime import datetime, timezone
        for d,before,after in [('2026-01-15',5,6),('2026-07-15',4,5)]:
            y,m,day=map(int,d.split('-'))
            self.assertNotEqual(main.due_day(datetime(y,m,day,before,59,tzinfo=timezone.utc)),d)
            self.assertEqual(main.due_day(datetime(y,m,day,after,0,tzinfo=timezone.utc)),d)
    def test_signal_rules_and_sparse_data(self):
        days=[(date.today()-timedelta(days=i)).isoformat() for i in range(370,-1,-1) if (date.today()-timedelta(days=i)).weekday()<5]
        series=[[d,4.9 if i<len(days)-25 else 4.7-(i-(len(days)-25))*.006] for i,d in enumerate(days)]
        score,why,trend=main.signal_details(series,len(series)-1,'yield',{})
        self.assertEqual((score,trend),(0,'IMPROVING'))
        sparse=[[str(date.today()-timedelta(days=14*(24-i))),100.] for i in range(25)]
        self.assertIsNone(main.signal_details(sparse,24,'hy',{})[0])
        self.assertEqual(main.compute({'vix':[[days[-1],23.45]]})['vix_spot']['value'],23.45)
    def test_vix_futures_condition_and_momentum(self):
        days=[(date(2026,11,27)-timedelta(days=i)).isoformat() for i in range(14,-1,-1) if (date(2026,11,27)-timedelta(days=i)).weekday()<5]
        def signal(recent,prior):
            rows=[[d,prior if i<len(days)-3 else recent] for i,d in enumerate(days)]
            return main.signal_details(rows,len(rows)-1,'vix',{'vix':dict.fromkeys(days,50.)})
        self.assertEqual(signal(.9712,1.06)[::2],(1,'IMPROVING'))
        self.assertEqual(signal(1.04,.94)[::2],(-1,'DETERIORATING'))
        self.assertEqual(signal(1.00,1.00)[::2],(0,'STABLE'))
        self.assertEqual(signal(.98,.98)[0],0)
        self.assertEqual(signal(1.02,1.02)[0],0)
        self.assertEqual(main.signal_details([[days[-1],.97]],0,'vix',{})[::2],(1,'UNKNOWN'))
        self.assertIsNone(main.compute({'vix':[[days[-1],20.]],'vix3m':[[days[-1],25.]]})['current']['vix']['score'])

    def test_vx_contract_parse_and_roll(self):
        d=date(2026,11,18); e=date(2026,12,16); f=date(2027,1,20)
        self.assertEqual(main.vx_nominal_expiry(date(2026,12,1)),e)
        rows=main.parse_vx_contract('Trade Date,Settle\n11/17/2026,20.2\n11/18/2026,30\n11/16/2026,0\n',d)
        self.assertEqual(rows,{d-timedelta(days=1):20.2})
        prior=d-timedelta(days=1)
        contracts={d:{prior:20.2},e:{prior:20.8,d:21.},f:{prior:22.,d:22.}}
        self.assertEqual(main.build_vx_curve(contracts,prior,d),[(prior.isoformat(),20.2/20.8),(d.isoformat(),21./22.)])
        del contracts[e][prior]
        self.assertEqual(main.build_vx_curve(contracts,prior,d),[(d.isoformat(),21./22.)])

    def test_daily_quality_and_oil_momentum(self):
        end=date.today()
        days=[(end-timedelta(days=i)).isoformat() for i in range(365,-1,-1) if (end-timedelta(days=i)).weekday()<5]
        self.assertTrue(main.daily_quality([(d,100.) for d in days],end))
        self.assertFalse(main.daily_quality([(d,100.) for d in days[::10]],end))
        rows=[[d,100.] for d in days]
        for i in range(len(rows)-5,len(rows)): rows[i][1]=80.
        score,why,trend=main.signal_details(rows,len(rows)-1,'oil',{})
        self.assertEqual(trend,'IMPROVING')
        self.assertIn('possible demand shock',why)
    def test_context_does_not_vote(self):
        days=[(date.today()-timedelta(days=i)).isoformat() for i in range(320,-1,-1) if (date.today()-timedelta(days=i)).weekday()<5]
        rows=[[d,100+i] for i,d in enumerate(days)]
        p=main.compute({'sp500':rows,'dxy':rows})
        self.assertEqual((p['coverage'],p['verdict']),(0,0))
        self.assertEqual(p['current']['sp500']['score'],1)
        self.assertEqual(p['current']['dxy']['score'],-1)
        self.assertTrue(p['meta']['dxy']['context'])
    def test_filter_confirmation_dwell_and_override(self):
        f=main.RegimeFilter()
        for i in range(4): self.assertEqual(f.update(str(i),1),0)
        self.assertEqual(f.update('4',1),1)
        for i in range(5,14): self.assertEqual(f.update(str(i),0),1)
        self.assertEqual(f.update('14',0),0)
        self.assertEqual(f.update('15',-1,True),-1)
        self.assertEqual(f.update('16',None),0)
    def test_asymmetric_confirmation(self):
        f=main.RegimeFilter()
        for i in range(5): f.update(str(i),1)
        self.assertEqual(f.state,1)
        # A mature green regime survives nine neutral observations.
        for i in range(5,15): self.assertEqual(f.update(str(i),1),1)
        for i in range(15,24): self.assertEqual(f.update(str(i),0),1)
        self.assertEqual(f.update('24',0),0)
        # Red still requires only five confirmations after dwell.
        for i in range(25,35): self.assertEqual(f.update(str(i),0),0)
        for i in range(35,39): self.assertEqual(f.update(str(i),-1),0)
        self.assertEqual(f.update('39',-1),-1)
    def test_dual_stress(self):
        detail={'vix':{'score':-1},'hy':{'score':-1},'oil':{'score':1},'yield':{'score':1},'breadth':{'score':1}}
        self.assertEqual(main.candidate_from(detail),(-1,5,3,2,True))
    def test_credit_veto(self):
        def result(hy,vix,oil,yld,breadth):
            return main.candidate_from({k:{'score':v} for k,v in zip(('hy','vix','oil','yield','breadth'),(hy,vix,oil,yld,breadth))})[0]
        self.assertEqual(result(1,1,1,-1,0),1)
        self.assertEqual(result(0,1,1,1,0),0)
        self.assertEqual(result(-1,1,1,1,1),0)
        self.assertEqual(result(None,1,1,1,-1),1)
        self.assertEqual(result(None,0,1,1,1),0)
        self.assertIsNone(result(None,1,1,1,None))
        self.assertEqual(result(None,-1,-1,-1,0),-1)
    def test_no_credit_history_is_provisional(self):
        days=[(date.today()-timedelta(days=i)).isoformat() for i in range(400,-1,-1) if (date.today()-timedelta(days=i)).weekday()<5]
        def s(v):return [[d,v] for d in days]
        raw={'oil':s(80.),'yield':s(3.),'vix':s(15.),'vx_curve':s(.95),'rsp':s(100.),'spy':s(100.)}
        result=main.compute(raw)
        self.assertTrue(result['hy_missing'])
        self.assertTrue(result['regimes'][-1][10])
        self.assertEqual(result['coverage'],4)
        self.assertEqual(result['verdict'],1)
    def test_retry_backoff_and_durable_claim(self):
        import tempfile
        from unittest.mock import patch
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as directory, patch.object(main,'DB',None), patch.object(main,'SQLITE',directory+'/test.sqlite3'):
            main.init()
            instant=datetime(2026,1,15,6,tzinfo=timezone.utc)
            day='2026-01-15'
            started,attempts,errors=main.claim_daily(day,instant)
            self.assertEqual((attempts,errors),(1,{}))
            self.assertIsNone(main.claim_daily(day,instant+timedelta(minutes=1)))
            main.finish_daily(day,started,attempts,{'hy':'TimeoutError'},instant)
            status=main.read_daily_status(day)
            self.assertEqual(status['state'],'retry_wait')
            self.assertIsNone(status['last_success'])
            self.assertIsNone(main.claim_daily(day,instant+timedelta(minutes=4)))
            start2,a2,failed=main.claim_daily(day,instant+timedelta(minutes=5))
            self.assertEqual((a2,failed),(2,{'hy':'TimeoutError'}))
            main.finish_daily(day,start2,a2,{},instant+timedelta(minutes=6))
            self.assertEqual(main.read_daily_status(day)['state'],'done')
            self.assertIsNone(main.claim_daily(day,instant+timedelta(hours=5)))
            self.assertEqual(main.retry_delay(99),60)
    def test_interrupted_sync_lease(self):
        import tempfile
        from unittest.mock import patch
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as directory, patch.object(main,'DB',None), patch.object(main,'SQLITE',directory+'/test.sqlite3'):
            main.init()
            instant=datetime(2026,1,15,6,tzinfo=timezone.utc)
            day='2026-01-15'
            first=main.claim_daily(day,instant)
            second=main.claim_daily(day,instant+timedelta(minutes=61))
            self.assertEqual(second[1],2)
            self.assertFalse(main.finish_daily(day,first[0],1,{},instant+timedelta(minutes=62)))
            self.assertEqual(main.read_daily_status(day)['state'],'running')
    def test_empty(self):
        p=main.compute({});self.assertEqual((p['verdict'],p['coverage']),(0,0))
    def test_direction_and_stale(self):
        days=[(date.today()-timedelta(days=i)).isoformat() for i in range(400,-1,-1) if (date.today()-timedelta(days=i)).weekday()<5]
        def s(f):return [[d,f(i)] for i,d in enumerate(days)]
        raw={'oil':s(lambda i:80.),'yield':s(lambda i:3.),'hy':s(lambda i:3.),'vix':s(lambda i:15.),'vx_curve':s(lambda i:.95),'rsp':s(lambda i:100+i*.5),'spy':s(lambda i:100+i*.2)}
        result=main.compute(raw); self.assertEqual(result['verdict'],1);self.assertEqual(result['coverage'],5)
        stale={k:[[str(date.fromisoformat(d)-timedelta(days=60)),v] for d,v in a] for k,a in raw.items()}; result=main.compute(stale); self.assertEqual((result['verdict'],result['coverage']),(0,0))
    def test_no_lookahead(self):
        dates=[(date.today()-timedelta(days=29-i)).isoformat() for i in range(30)]
        raw={'oil':[[d,100+i] for i,d in enumerate(dates)]}; p=main.compute(raw); q=main.compute({'oil':raw['oil'][:25]});self.assertEqual([r for r in p['regimes'] if r[0]<=dates[24]],q['regimes'])

if __name__=='__main__': unittest.main()
