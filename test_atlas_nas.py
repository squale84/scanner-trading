import sys,unittest,copy,asyncio
from contextlib import contextmanager
from pathlib import Path
from fastapi import FastAPI,HTTPException
import httpx
# Deployment keeps existing Gold module byte-for-byte; local tests load verified stage.
sys.path.insert(0,str(Path(__file__).resolve().parent.parent/'v48_radar_guard_stage'))
import atlas_v48 as gold
import atlas_v48_nas as nas
NOW=1800000000000; START=((NOW//300000)+1)*300000
class Tests(unittest.TestCase):
 def setUp(self):self.g=gold.empty();self.n=nas.empty();self.gt=gold.arm(self.g,NOW);self.nt=nas.arm(self.n,NOW)
 def e(self,module='PB_PRO',side='BUY',kind='entry',rr=2.1):
  e=28000;d=dict(schema='atlas.v48.audit.1',kind=kind,version=nas.VERSION,profile=f'NAS100_M5_PBPRO_01_EMA_RR2.1_FROM{START}',symbol=nas.SYMBOL,tf='5',side=side,module=module,entry_ms=START,event_ms=START,entry=e,sl=e-10 if side=='BUY' else e+10,tp=e+10*rr if side=='BUY' else e-10*rr)
  if kind=='entry':d.update(regime_h4='UP',regime_h1='UP',scenario='CONTINUATION' if module=='PB_PRO' else 'UNKNOWN',proofs={'pb_retest_confirmed':True,'pb_zone_touched':True,'strong_reaction':False,'mss_close_aligned':True})
  else:d.update(event_ms=START+600000,reason='TP',result_r=rr,mfe_r=1.5,mae_r=.2,path_complete=True,same_bar_hit=False)
  return d
 def a(self,e):return nas.accept_live(self.n,e,self.nt,now=START+900000)
 def test_pair_pf(self):
  self.a(self.e());self.a(self.e(kind='exit'));self.a(self.e('BASE','SELL'));x=self.e('BASE','SELL','exit');x.update(reason='SL',result_r=-1);self.a(x);t=nas.report_live(self.n)['totals'];self.assertEqual((t['closed'],t['wins'],t['losses'],t['pf'],t['net_r']),(2,1,1,2.1,1.1));self.assertEqual(gold.report_live(self.g)['totals']['closed'],0)
 def test_pb_sell_denied(self):
  with self.assertRaisesRegex(ValueError,'route'):self.a(self.e(side='SELL'))
 def test_rr_and_other_profiles(self):
  for field,v in [('symbol','FOREXCOM:XAUUSD'),('version',gold.VERSION),('profile',f'GOLD_M5_H4_GUARD_01_EMA_RR3.2_FROM{START}'),('tp',28032)]:
   p=self.e();p[field]=v
   with self.assertRaises(ValueError):self.a(p)
 def test_cross_token(self):
  with self.assertRaises(HTTPException):nas.accept_live(self.n,self.e(),self.gt,now=START+900000)
  with self.assertRaises(HTTPException):gold.accept_live(self.g,self.e(),self.nt,now=START+900000)
 def test_exit_first_duplicate(self):
  self.assertEqual(self.a(self.e(kind='exit'))['status'],'pending-entry');self.assertEqual(self.a(self.e(kind='exit'))['status'],'duplicate');self.a(self.e());self.assertEqual(nas.report_live(self.n)['totals']['closed'],1)
 def test_proof(self):
  a=nas.assess_entry(self.e());self.assertTrue(a['criteria']['Contact OB/FVG PB+']);self.assertTrue(a['criteria']['Confirmation après retest PB+']);self.assertNotIn('Réaction forte',a['criteria']);self.assertIsNone(a['criteria']['MSS post-sweep confirmé'])
 def test_routes_isolated(self):
  old=[gold.pg_state,nas.pg_state,gold.time.time];
  @contextmanager
  def fake(st,write=False):
   work=copy.deepcopy(st);yield work
   if write:st.clear();st.update(work)
  gold.pg_state=lambda write=False:fake(self.g,write);nas.pg_state=lambda write=False:fake(self.n,write);gold.time.time=lambda:(START+900000)/1000
  app=FastAPI();gold.register(app,lambda r:r.headers.get('x-test')=='yes');nas.register(app,lambda r:r.headers.get('x-test')=='yes')
  async def run():
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://test') as c:
    for path in ['/api/v48/status','/api/v48/nas100/status']:self.assertEqual((await c.get(path)).status_code,401)
    p=self.e();p['audit_token']=self.nt;self.assertEqual((await c.post('/webhook/v48/nas100',json=p)).status_code,200);self.assertEqual((await c.post('/webhook/v48',json=p)).status_code,403)
    g=(await c.get('/api/v48/status',headers={'x-test':'yes'})).json();n=(await c.get('/api/v48/nas100/status',headers={'x-test':'yes'})).json();self.assertEqual(g['totals']['open'],0);self.assertEqual(n['totals']['open'],1);self.assertNotIn(self.nt,str(n));self.assertNotIn(self.gt,str(g))
  try:asyncio.run(run())
  finally:gold.pg_state,nas.pg_state,gold.time.time=old
if __name__=='__main__':unittest.main()
