import os,copy,asyncio
from contextlib import contextmanager
from fastapi import FastAPI,HTTPException
import httpx
import atlas_v48 as a
import unittest
BASE=1800000000000
START=((BASE//300000)+1)*300000
class Test(unittest.TestCase):
    def setUp(self):
        self.st=a.empty();self.token=a.arm(self.st,now=BASE)
    def event(self,kind="entry",side="BUY"):
        d=dict(schema="atlas.v48.audit.1",kind=kind,version=a.VERSION,profile=f"GOLD_M5_H4_GUARD_01_EMA_RR3.2_FROM{START}",symbol=a.SYMBOL,tf="5",side=side,module="BASE",entry_ms=START,event_ms=START,entry=3600,sl=3590 if side=="BUY" else 3610,tp=3632 if side=="BUY" else 3568)
        if kind=="entry": d.update(regime_h4="MIXED",regime_h1="UP",scenario="UNKNOWN",proofs={"mss_close_aligned":True,"bos_close_aligned":True,"discount":True})
        else: d.update(event_ms=START+600000,reason="TP",result_r=3.2,mfe_r=1.5,mae_r=.2,path_complete=True,same_bar_hit=False)
        return d
    def accept(self,p,t=None):return a.accept_live(self.st,p,self.token if t is None else t,now=START+900000)
    def test_hash_token(self):self.assertNotIn(self.token,str(self.st))
    def test_not_armed(self):
        self.st=a.empty()
        with self.assertRaises(HTTPException):self.accept(self.event())
    def test_auth(self):
        with self.assertRaises(HTTPException):self.accept(self.event(),"z"*43)
    def test_entry_exit_duplicate(self):
        e,x=self.event(),self.event("exit")
        self.assertEqual(self.accept(e)["status"],"accepted")
        self.assertEqual(self.accept(e)["status"],"duplicate")
        self.assertEqual(a.report_live(self.st)["totals"]["closed"],0)
        self.accept(x);self.accept(x)
        n=a.report_live(self.st)["totals"];self.assertEqual(n["closed"],1);self.assertEqual(n["net_r"],3.2);self.assertIsNone(n["pf"])
    def test_exit_first(self):
        self.assertEqual(self.accept(self.event("exit","SELL"))["status"],"pending-entry")
        self.assertEqual(a.report_live(self.st)["totals"]["pending"],1)
        self.accept(self.event(side="SELL"));self.assertEqual(a.report_live(self.st)["totals"]["wins"],1)
    def test_winner_loser_pf(self):
        self.accept(self.event());self.accept(self.event("exit"))
        self.accept(self.event(side="SELL"))
        x=self.event("exit","SELL");x.update(reason="SL",result_r=-1);self.accept(x)
        n=a.report_live(self.st)["totals"];self.assertEqual(n["pf"],3.2);self.assertEqual(n["net_r"],2.2)
    def test_conflict(self):
        self.accept(self.event());p=self.event();p["module"]="PREP"
        with self.assertRaisesRegex(ValueError,"conflicting-event"):self.accept(p)
        with self.assertRaisesRegex(ValueError,"entry-exit-mismatch"):
            p=self.event("exit");p["module"]="PREP";self.accept(p)
    def test_profile(self):
        for k,v in [("symbol","CAPITALCOM:NAS100"),("version","V48_OTHER"),("version","V48_ATLAS_OBS_01"),("profile","GOLD_M5_REF_01_EMA_RR3.2_FROM"+str(START)),("profile","GOLD_M5_H4_GUARD_01_DOW_RR3.2_FROM"+str(START)),("tp",3630),("entry_ms",START-300000)]:
            p=self.event();p[k]=v
            with self.assertRaises(ValueError):self.accept(p)
    def test_mss_unknown(self):
        p=self.event(side="SELL");p["proofs"]={"mss_close_aligned":True,"bos_close_aligned":True}
        self.assertIsNone(a.assess_entry(p)["criteria"]["MSS post-sweep confirmé"])
        p["proofs"]["mss_close_aligned"]=False
        self.assertFalse(a.assess_entry(p)["criteria"]["MSS post-sweep confirmé"])
    def test_rotate(self):
        with self.assertRaises(ValueError):a.arm(self.st,BASE)
        t=a.arm(self.st,BASE,rotate=True);self.assertNotEqual(t,self.token)
        self.token=t;self.accept(self.event())
        with self.assertRaises(ValueError):a.arm(self.st,BASE,rotate=True)
    def test_start_frozen(self):
        self.accept(self.event())
        p=self.event(side="SELL");p["profile"]=f"GOLD_M5_H4_GUARD_01_EMA_RR3.2_FROM{START+300000}";p["entry_ms"]=p["event_ms"]=START+300000
        with self.assertRaisesRegex(ValueError,"profile-already-frozen"):self.accept(p)
    def test_http(self):
        saved=a.pg_state;st=self.st
        @contextmanager
        def mock(write=False):
            work=copy.deepcopy(st)
            yield work
            if write:st.clear();st.update(work)
        a.pg_state=mock
        app=FastAPI();a.register(app,lambda r:r.headers.get("x-test")=="admin")
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://test") as c:
                self.assertEqual((await c.get("/api/v48/status")).status_code,401)
                self.assertEqual((await c.get("/api/v48/health")).json()["storage"],"postgres")
                self.assertEqual((await c.post("/api/v48/arm",json={})).status_code,401)
                self.assertEqual((await c.post("/webhook/v48",content="wrong")).status_code,415)
                self.assertEqual((await c.post("/webhook/v48",json={"audit_token":"fake"})).status_code,403)
                # time in fixture is future relative to test runtime, use clock override
                old=a.time.time;a.time.time=lambda:(START+900000)/1000
                try:
                    p=self.event();p["audit_token"]=self.token
                    self.assertEqual((await c.post("/webhook/v48",json=p)).status_code,200)
                    self.assertEqual((await c.post("/webhook/v48",json=p)).json()["status"],"duplicate")
                    r=await c.get("/api/v48/status",headers={"x-test":"admin"})
                    self.assertEqual(r.json()["totals"]["open"],1)
                    self.assertNotIn(self.token,r.text)
                finally:a.time.time=old
        try:asyncio.run(run())
        finally:a.pg_state=saved
if __name__=="__main__":unittest.main(verbosity=2)
