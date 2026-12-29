"""V48 NAS100 M5 : observation seulement, stockage séparé et transactionnel."""
import json, math, hmac, hashlib, re, secrets, time, os
from contextlib import contextmanager
from datetime import datetime, timezone
from fastapi import Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
KEYS = ("version", "profile", "symbol", "tf", "side", "entry_ms")
ALLOWED_PROOFS = {
    "fvg_h4_touched","ob_h4_touched","sweep_ssl","sweep_bsl","mss_close_aligned","mss_wick_aligned",
    "bos_close_aligned","ifvg_retest","fvg_retest","discount","premium",
    "strong_reaction","prep_reclaim","no_fresh_opposite","range_ny_confluence","pb_retest_confirmed","pb_zone_touched",
}
BASE_FIELDS = set(KEYS) | {"schema","kind","module","event_ms","entry","sl","tp"}
ENTRY_FIELDS = BASE_FIELDS | {"regime_h4","regime_h1","scenario","proofs"}
EXIT_FIELDS = BASE_FIELDS | {"reason","result_r","mfe_r","mae_r","path_complete","same_bar_hit"}
MAX_BODY = 8192

def bad(msg): raise ValueError(msg)
def num(x): return type(x) in (int,float) and math.isfinite(x)
def one_of(x, choices): return isinstance(x,str) and x in choices
def pick(p, field):
    return p.get("proofs",{}).get(field)
def tri_or(*states):
    if any(v is True for v in states): return True
    if all(v is False for v in states): return False
    return None

def assess_entry(p):
    """Checklist expérimentale ICT, indépendante du résultat. Jamais un filtre moteur."""
    pr = p["proofs"]
    zone = tri_or(pr.get("fvg_h4_touched"),pr.get("ob_h4_touched"))
    structure = False if pr.get("mss_close_aligned") is False else None
    loc = pr.get("discount" if p["side"]=="BUY" else "premium")
    criteria = {"POI H4":zone,"MSS post-sweep confirmé":structure,"Position P/D":loc}
    if p["scenario"]=="REVERSAL":
        criteria["Sweep contraire"] = pr.get("sweep_ssl" if p["side"]=="BUY" else "sweep_bsl")
    elif p["scenario"]=="CONTINUATION":
        criteria["Retest FVG/IFVG"] = tri_or(pr.get("fvg_retest"),pr.get("ifvg_retest"))
    else:
        criteria["Scénario identifié"]=None
    if p["module"]=="PB_PRO":
        criteria["Contact OB/FVG PB+"] = pr.get("pb_zone_touched")
        criteria["Confirmation après retest PB+"] = pr.get("pb_retest_confirmed")
    negatives=[k for k,v in criteria.items() if v is False]
    unknown=[k for k,v in criteria.items() if v is None]
    label=("NON CONFORME AU CHECKLIST" if negatives else
           "INCOMPLET / NON VÉRIFIABLE" if unknown else "CONFORME AU CHECKLIST")
    h4,h1=p["regime_h4"],p["regime_h1"]
    direction="UP" if p["side"]=="BUY" else "DOWN"
    def side_alignment(d):
        return "ALIGNED" if d==direction else "AGAINST" if d in ("UP","DOWN") else "UNDETERMINED"
    relation=("ALIGNED" if h4==h1 else "DIVERGENT") if h4 in ("UP","DOWN") and h1 in ("UP","DOWN") else "UNDETERMINED"
    return {"niveau_mss_rapide_cloture":pr.get("mss_close_aligned"),"bos_observe":pr.get("bos_close_aligned"),"label":label,"criteria":criteria,"absents":negatives,"inconnus":unknown,
            "alignment":{"h4":side_alignment(h4),"h1":side_alignment(h1),"h4_h1":relation},
            "mss_wick_observed":pr.get("mss_wick_aligned")}

def assess_exit(p):
    flags=[]
    if p["reason"]=="SL" and p["path_complete"] and p["mfe_r"] is not None and p["mfe_r"]>=1:
        flags.append("A atteint au moins +1R avant le SL : examiner gestion et objectif")
    if p["same_bar_hit"] is True:
        flags.append("TP et SL touchés sur même barre : ordre intrabar inconnu")
    if not p["path_complete"]:
        flags.append("Trajectoire incomplète : placement SL/TP non évalué")
    return {"result_r":p["result_r"],"mfe_r":p["mfe_r"],"mae_r":p["mae_r"],"observations":flags}

def validate(p):
    if not isinstance(p,dict) or p.get("schema")!="atlas.v48.audit.1": bad("schema")
    kind=p.get("kind")
    if not one_of(kind,("entry","exit")): bad("kind")
    if set(p)!=(ENTRY_FIELDS if kind=="entry" else EXIT_FIELDS): bad("fields")
    for k in ("version","profile","symbol"):
        if not isinstance(p[k],str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,70}", p[k]): bad(k)
    if not p["version"].startswith("V48"): bad("version")
    if p["tf"]!="5" or not one_of(p["side"],("BUY","SELL")) or not one_of(p["module"],("BASE","PB_PRO")) or (p["module"]=="PB_PRO" and p["side"]!="BUY"): bad("route")
    if type(p["entry_ms"]) is not int or type(p["event_ms"]) is not int or not (0<p["entry_ms"]<=p["event_ms"]<=4102444800000): bad("time")
    if p["entry_ms"]%300000 or p["event_ms"]%300000: bad("not-m5-close")
    if (kind=="entry" and p["event_ms"]!=p["entry_ms"]) or (kind=="exit" and p["event_ms"]<=p["entry_ms"]): bad("event-order")
    e,s,t=(p[k] for k in ("entry","sl","tp"))
    if not all(num(v) and v>0 for v in (e,s,t)) or not (s<e<t if p["side"]=="BUY" else t<e<s): bad("risk-order")
    if kind=="entry":
        for k in ("regime_h4","regime_h1"):
            if not one_of(p[k],("UP","DOWN","RANGE_CANDIDATE","MIXED","UNKNOWN")): bad(k)
        if not one_of(p["scenario"],("REVERSAL","CONTINUATION","UNKNOWN")): bad("scenario")
        pr=p["proofs"]
        if not isinstance(pr,dict) or not set(pr)<=ALLOWED_PROOFS or any(type(v) is not bool and v is not None for v in pr.values()): bad("proofs")
    else:
        if not one_of(p["reason"],("TP","SL")): bad("reason")
        expected=abs(t-e)/abs(e-s) if p["reason"]=="TP" else -1
        if not num(p["result_r"]) or abs(expected-p["result_r"])>0.02: bad("result-r")
        for k in ("mfe_r","mae_r"):
            if p[k] is not None and not (num(p[k]) and p[k]>=0): bad(k)
        if type(p["path_complete"]) is not bool or (p["same_bar_hit"] is not None and type(p["same_bar_hit"]) is not bool): bad("trajectory")
        if p["path_complete"] and (p["mfe_r"] is None or p["mae_r"] is None): bad("trajectory-missing")
        if p["same_bar_hit"] is True and p["reason"]!="SL": bad("same-bar-conservative")
    return "|".join(str(p[k]) for k in KEYS)


PROFILE = re.compile(r"NAS100_M5_PBPRO_01_EMA_RR2\.1_FROM([0-9]{13})\Z")
SYMBOL = "CAPITALCOM:NAS100"
VERSION = "V48_ATLAS_NAS_PB_01"
MAX_EVENTS = 3000
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}
DDL = """CREATE TABLE IF NOT EXISTS atlas_v48_nas_observation_state (
    id integer PRIMARY KEY CHECK (id = 1), content jsonb NOT NULL
)"""

def empty():
    return {"token_hash": None, "armed_ms": None, "start_ms": None, "events": {}}

@contextmanager
def pg_state(write=False):
    """Dedicated row; atomic commit before OK. Never uses the legacy journal or fallback disk."""
    import psycopg
    from psycopg.types.json import Jsonb
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("no database")
    with psycopg.connect(url, connect_timeout=3) as con:
        with con.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '2500ms'")
            cur.execute("SET LOCAL lock_timeout = '1500ms'")
            cur.execute(DDL)
            cur.execute("INSERT INTO atlas_v48_nas_observation_state (id,content) VALUES (1,%s) ON CONFLICT DO NOTHING", (Jsonb(empty()),))
            cur.execute("SELECT content FROM atlas_v48_nas_observation_state WHERE id=1" + (" FOR UPDATE" if write else ""))
            state = cur.fetchone()[0]
            yield state
            if write:
                cur.execute("UPDATE atlas_v48_nas_observation_state SET content=%s WHERE id=1", (Jsonb(state),))

def arm(state, now=None, rotate=False):
    if state["events"] or (state["token_hash"] and not rotate):
        bad("already-armed")
    now = int(time.time()*1000) if now is None else now
    token = secrets.token_urlsafe(32)
    state["token_hash"] = hashlib.sha256(token.encode()).hexdigest()
    state["armed_ms"] = now
    # start is the first accepted entry, not preparation; chosen by user in Pine
    state["start_ms"] = None
    return token

def accept_live(state, p, token, now=None):
    now = int(time.time()*1000) if now is None else now
    if not state["token_hash"]:
        raise HTTPException(503,"observation-not-armed")
    if not isinstance(token,str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token) or not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(),state["token_hash"]):
        raise HTTPException(403,"not-authorized")
    key = validate(p)
    match = PROFILE.fullmatch(p["profile"])
    if p["version"] != VERSION or p["symbol"] != SYMBOL or not match: bad("profile-not-allowed")
    start = int(match.group(1))
    if start < state["armed_ms"] or start%300000 or p["entry_ms"] < start or p["event_ms"] > now+120000:
        bad("observation-window")
    risk = abs(p["entry"]-p["sl"])
    if abs(abs(p["tp"]-p["entry"])/risk-2.1)>0.02: bad("wrong-rr")
    # Freeze the exact profile once the first event is received.
    if state["start_ms"] is not None and state["start_ms"]!=start: bad("profile-already-frozen")
    trades = state["events"]
    trade=trades.get(key,{})
    old=trade.get(p["kind"])
    if old is not None:
        if old==p: return {"status":"duplicate"}
        bad("conflicting-event")
    other=trade.get("entry" if p["kind"]=="exit" else "exit")
    if other and any(p[k]!=other[k] for k in ("entry","sl","tp","module")):
        bad("entry-exit-mismatch")
    if sum(len(t) for t in trades.values())>=MAX_EVENTS: raise HTTPException(503,"observation-capacity")
    trade[p["kind"]]=p
    trades[key]=trade
    state["start_ms"]=start
    return {"status":"pending-entry" if p["kind"]=="exit" and not other else "accepted"}

def totals(trades):
    out={"closed":0,"wins":0,"losses":0,"gross_win":0.0,"gross_loss":0.0,"open":0,"pending":0}
    for t in trades:
        e,x=t.get("entry"),t.get("exit")
        if e and x:
            r=x["result_r"]
            out["closed"]+=1
            out["wins"]+=r>0
            out["losses"]+=r<0
            out["gross_win"]+=max(r,0)
            out["gross_loss"]+=max(-r,0)
        elif e: out["open"]+=1
        else: out["pending"]+=1
    out["pf"]=round(out["gross_win"]/out["gross_loss"],4) if out["gross_loss"] else None
    out["net_r"]=round(out["gross_win"]-out["gross_loss"],4)
    out["win_rate"]=round(100*out["wins"]/out["closed"],2) if out["closed"] else None
    return out

def report_live(state):
    trades=list(state["events"].values())
    trades.sort(key=lambda t:(t.get("entry") or t["exit"])["entry_ms"],reverse=True)
    by={}
    for t in trades:
        e=t.get("entry")
        if e and t.get("exit"):
            k=(e["regime_h4"],e["side"],e["module"])
            by.setdefault(k,[]).append(t)
    return {"armed":bool(state["token_hash"]),"armed_ms":state["armed_ms"],"start_ms":state["start_ms"],
            "totals":totals(trades),"groups":[{"h4":k[0],"side":k[1],"module":k[2],**totals(v)} for k,v in sorted(by.items())],
            "trades":[{**t,"audit_entry":assess_entry(t["entry"]) if "entry" in t else None,
                        "audit_exit":assess_exit(t["exit"]) if "exit" in t else None} for t in trades],
            "orders":False,"delivery_complete":None}

def register(app, admin_ok):
    def require_admin(req):
        if not admin_ok(req): raise HTTPException(401,"auth-required")
    def response(data,status=200): return JSONResponse(data,status_code=status,headers=HEADERS)

    @app.get("/atlas-v48/nas100", include_in_schema=False)
    def page():
        return FileResponse(os.path.join(os.path.dirname(__file__),"atlas_v48_nas.html"),headers=HEADERS)

    @app.get("/api/v48/nas100/health", include_in_schema=False)
    def health():
        try:
            with pg_state() as state:
                if not isinstance(state.get("events"),dict): raise RuntimeError("invalid state")
            return response({"status":"ready","storage":"postgres","orders":False})
        except Exception:
            return response({"status":"unavailable","orders":False},503)

    @app.get("/api/v48/nas100/status", include_in_schema=False)
    def status(req:Request):
        require_admin(req)
        try:
            with pg_state() as state:
                d=report_live(state)
            return response(d)
        except Exception:
            return response({"error":"persistent-storage-unavailable"},503)

    @app.post("/api/v48/nas100/arm", include_in_schema=False)
    def arm_route(req:Request):
        require_admin(req)
        if req.headers.get("content-type","").split(";")[0]!="application/json":
            raise HTTPException(415,"json-required")
        try:
            with pg_state(write=True) as state:
                token=arm(state, rotate=req.query_params.get("rotate")=="1")
                armed_ms=state["armed_ms"]
            return response({"audit_token":token,"armed_ms":armed_ms})
        except ValueError:
            return response({"error":"already-armed"},409)
        except Exception:
            return response({"error":"persistent-storage-unavailable"},503)

    @app.post("/api/v48/nas100/disarm", include_in_schema=False)
    def disarm(req:Request):
        require_admin(req)
        if req.headers.get("content-type","").split(";")[0]!="application/json":
            raise HTTPException(415,"json-required")
        # Conserves events. Do not silently mix future test profiles.
        try:
            with pg_state(write=True) as state:
                state["token_hash"]=None
            return response({"status":"paused"})
        except Exception:
            return response({"error":"persistent-storage-unavailable"},503)

    @app.post("/webhook/v48/nas100", include_in_schema=False)
    async def receive(req:Request):
        if req.headers.get("content-type","").split(";")[0].strip().lower()!="application/json":
            raise HTTPException(415,"json-required")
        body=bytearray()
        async for chunk in req.stream():
            if len(body)+len(chunk)>MAX_BODY: raise HTTPException(413,"too-large")
            body.extend(chunk)
        try:
            p=json.loads(body)
            if not isinstance(p,dict): bad("invalid-json")
        except (ValueError,RecursionError): raise HTTPException(400,"invalid-json")
        token=p.pop("audit_token",None)
        from starlette.concurrency import run_in_threadpool
        def persist():
            with pg_state(write=True) as state:
                return accept_live(state,p,token)
        try: return response(await run_in_threadpool(persist))
        except HTTPException: raise
        except ValueError as ex:
            return response({"error":str(ex)},409 if str(ex) in ("conflicting-event","entry-exit-mismatch","profile-already-frozen") else 422)
        except Exception:
            return response({"error":"persistent-storage-unavailable"},503)
