import argparse, json, os, secrets, sys, time
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

VERSION="0.1.0"; START=time.time(); SESSION_SECRET=""
app=FastAPI(title="Agentoria Validation Backend",version=VERSION)

@app.middleware("http")
async def guard(request:Request,call_next):
    host=request.headers.get("host","")
    allowed={f"127.0.0.1:{request.url.port}",f"localhost:{request.url.port}"}
    if host not in allowed:
        return JSONResponse({"error":"invalid_host"},status_code=400)
    origin=request.headers.get("origin")
    if origin and origin not in {"tauri://localhost","http://tauri.localhost"}:
        return JSONResponse({"error":"invalid_origin"},status_code=403)
    length=int(request.headers.get("content-length") or 0)
    if length>16384:
        return JSONResponse({"error":"request_too_large"},status_code=413)
    return await call_next(request)

def require_session(value:str|None):
    if not SESSION_SECRET or not value or not secrets.compare_digest(value,SESSION_SECRET):
        raise HTTPException(401,"unauthorized")

@app.get("/health")
def health(): return {"status":"ok","service":"agentoria-backend","version":VERSION,"uptimeSeconds":round(time.time()-START,3)}
@app.get("/ready")
def ready(): return {"ready":True,"version":VERSION}
@app.get("/version")
def version(): return {"version":VERSION}
@app.get("/api/status")
def status(x_agentoria_session:str|None=Header(default=None)):
    require_session(x_agentoria_session); return {"status":"protected-ok"}
class TaskIn(BaseModel): title:str
@app.post("/api/tasks")
def create_task(body:TaskIn,x_agentoria_session:str|None=Header(default=None)):
    require_session(x_agentoria_session)
    if not body.title.strip(): raise HTTPException(422,"title required")
    return {"title":body.title,"status":"todo"}

def main():
    global SESSION_SECRET
    ap=argparse.ArgumentParser(); ap.add_argument("--host",default="127.0.0.1"); ap.add_argument("--port",type=int,default=0); ap.add_argument("--stdio-config",action="store_true"); a=ap.parse_args()
    if a.host!="127.0.0.1": raise SystemExit("only 127.0.0.1 is allowed")
    port=a.port
    if a.stdio_config:
        cfg=json.loads(sys.stdin.readline()); SESSION_SECRET=cfg["sessionSecret"]; port=int(cfg.get("port",port))
    else:
        SESSION_SECRET=os.environ.get("AGENTORIA_VALIDATION_SESSION","")
    if port<=0: raise SystemExit("explicit free port required")
    print(json.dumps({"event":"starting","host":a.host,"port":port,"version":VERSION}),flush=True)
    uvicorn.run(app,host=a.host,port=port,log_level="warning",access_log=False)
if __name__=="__main__": main()
