import os,sys
sys.path.insert(0,os.path.join(os.path.dirname(__file__),'..','src'))
import backend
from fastapi.testclient import TestClient
backend.SESSION_SECRET='test-secret-not-real'
c=TestClient(backend.app,base_url='http://127.0.0.1:8765')
def test_health(): assert c.get('/health').json()['status']=='ok'
def test_ready_version(): assert c.get('/ready').json()['ready']; assert c.get('/version').json()['version']=='0.1.0'
def test_auth_required(): assert c.get('/api/status').status_code==401
def test_auth_ok(): assert c.get('/api/status',headers={'X-Agentoria-Session':'test-secret-not-real'}).status_code==200
def test_task(): assert c.post('/api/tasks',json={'title':'x'},headers={'X-Agentoria-Session':'test-secret-not-real'}).json()['status']=='todo'
def test_oversized_chunked_body_rejected():
 def gen():
  for _ in range(20): yield b'x'*2000
 r=c.post('/api/tasks',content=gen(),headers={'X-Agentoria-Session':'test-secret-not-real','Content-Type':'application/json'})
 assert r.status_code==413
def test_small_chunked_body_accepted():
 def gen(): yield b'{"title":'; yield b'"chunked"}'
 r=c.post('/api/tasks',content=gen(),headers={'X-Agentoria-Session':'test-secret-not-real','Content-Type':'application/json'})
 assert r.status_code==200 and r.json()['title']=='chunked'
def test_malformed_content_length_rejected():
 import asyncio
 sent=[]
 async def receive(): return {'type':'http.request','body':b'{}','more_body':False}
 async def send(m): sent.append(m)
 scope={'type':'http','method':'POST','path':'/api/tasks','headers':[(b'host',b'127.0.0.1:8765'),(b'content-length',b'not-a-number')],'server':('127.0.0.1',8765),'query_string':b''}
 asyncio.run(backend.app(scope,receive,send))
 assert sent[0]['status']==400
def test_duplicate_and_ambiguous_headers_rejected():
 import httpx
 transport=httpx.ASGITransport(app=backend.app)
 async def run():
  async with httpx.AsyncClient(transport=transport,base_url='http://127.0.0.1') as ac:
   r=await ac.post('/api/tasks',content=b'{}',headers=[('Host','127.0.0.1'),('Content-Length','5_0'),('X-Agentoria-Session','test-secret-not-real')])
   return r.status_code
 import asyncio; assert asyncio.run(run()) in (400,422)
def test_docs_not_exposed():
 assert c.get('/docs').status_code==404
 assert c.get('/openapi.json').status_code==404
