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
    def test_empty(self):
        p=main.compute({});self.assertEqual((p['verdict'],p['coverage']),(0,0))
    def test_direction_and_stale(self):
        dates=[(date.today()-timedelta(days=29-i)).isoformat() for i in range(30)]
        def s(f):return [[d,f(i)] for i,d in enumerate(dates)]
        raw={'oil':s(lambda i:100-i),'yield':s(lambda i:5-i*.02),'hy':s(lambda i:5-i*.03),'vix':s(lambda i:23-i*.3),'vix3m':s(lambda i:25),'rsp':s(lambda i:100+i*.2),'spy':s(lambda i:100-i*.2)}
        p=main.compute(raw); self.assertEqual(p['verdict'],1);self.assertEqual(p['coverage'],5)
        stale={k:[[str(date.fromisoformat(d)-timedelta(days=60)),v] for d,v in a] for k,a in raw.items()}; p=main.compute(stale); self.assertEqual((p['verdict'],p['coverage']),(0,0))
    def test_no_lookahead(self):
        dates=[(date.today()-timedelta(days=29-i)).isoformat() for i in range(30)]
        raw={'oil':[[d,100+i] for i,d in enumerate(dates)]}; p=main.compute(raw); q=main.compute({'oil':raw['oil'][:25]});self.assertEqual(p['regimes'][:25],q['regimes'])

if __name__=='__main__': unittest.main()
