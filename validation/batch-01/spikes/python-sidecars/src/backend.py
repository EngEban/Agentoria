import argparse, json, os, secrets, sys, time
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

VERSION="0.1.0"; START=time.time(); SESSION_SECRET=""
app=FastAPI(title="Agentoria Validation Backend",version=VERSION)

MAX_BODY_BYTES=16384

class GuardMiddleware:
    """Pure-ASGI guard. Enforces Host/Origin and a hard request-body cap
    while streaming: the body is buffered only up to the cap (+1 byte to
    detect overflow), so chunked/streamed requests without Content-Length
    cannot bypass the limit or force unbounded buffering."""
    def __init__(self,app): self.app=app
    async def __call__(self,scope,receive,send):
        if scope["type"]!="http":
            await self.app(scope,receive,send); return
        headers={k.decode("latin-1").lower():v.decode("latin-1") for k,v in scope.get("headers",[])}
        port=scope.get("server",[None,None])[1]
        if headers.get("host","") not in {f"127.0.0.1:{port}",f"localhost:{port}"}:
            await JSONResponse({"error":"invalid_host"},status_code=400)(scope,receive,send); return
        origin=headers.get("origin")
        if origin and origin not in {"tauri://localhost","http://tauri.localhost"}:
            await JSONResponse({"error":"invalid_origin"},status_code=403)(scope,receive,send); return
        raw_length=headers.get("content-length")
        if raw_length is not None:
            try: length=int(raw_length)
            except ValueError:
                await JSONResponse({"error":"invalid_content_length"},status_code=400)(scope,receive,send); return
            if length<0:
                await JSONResponse({"error":"invalid_content_length"},status_code=400)(scope,receive,send); return
            if length>MAX_BODY_BYTES:
                await JSONResponse({"error":"request_too_large"},status_code=413)(scope,receive,send); return
        body=b""; more=True
        while more:
            message=await receive()
            if message["type"]=="http.disconnect":
                return
            if message["type"]!="http.request":
                continue
            chunk=message.get("body",b"")
            if len(body)+len(chunk)>MAX_BODY_BYTES:
                await JSONResponse({"error":"request_too_large"},status_code=413)(scope,receive,send); return
            body+=chunk; more=message.get("more_body",False)
        replayed=False
        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed=True
                return {"type":"http.request","body":body,"more_body":False}
            return await receive()
        await self.app(scope,replay_receive,send)

app.add_middleware(GuardMiddleware)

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
