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
