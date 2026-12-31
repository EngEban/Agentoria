import time,uuid,psutil
from sqlalchemy import create_engine,select,update,func
from sqlalchemy.orm import sessionmaker
from models import Base,Job,Attempt,Event,ToolResult,LedgerEntry
class StaleWorker(Exception):pass
class BudgetExceeded(Exception):pass
class Store:
 def __init__(self,url):
  self.engine=create_engine(url);Base.metadata.create_all(self.engine);self.S=sessionmaker(bind=self.engine,expire_on_commit=False)
 def create_job(self):
  jid=str(uuid.uuid4())
  with self.S() as s:s.add(Job(id=jid));s.add(Event(job_id=jid,kind='created'));s.commit()
  return jid
 def claim(self,jid,worker,lease_s=30,now=None):
  now=now or time.time()
  with self.S() as s:
   job=s.get(Job,jid)
   if job.status=='running' and job.lease_expires and job.lease_expires>now:return None
   token=job.fencing_token+1
   # Conditional update guards concurrent claimants on token/status snapshot.
   r=s.execute(update(Job).where(Job.id==jid,Job.fencing_token==job.fencing_token).values(status='running',fencing_token=token,lease_owner=worker,lease_expires=now+lease_s))
   if r.rowcount!=1:s.rollback();return None
   aid=str(uuid.uuid4());s.add(Attempt(id=aid,job_id=jid,worker=worker,fencing_token=token));s.add(Event(job_id=jid,kind='claimed',detail=worker));s.commit();return aid,token
 def _check(self,s,jid,aid,token):
  job=s.get(Job,jid);att=s.get(Attempt,aid)
  if not job or not att or job.fencing_token!=token or att.fencing_token!=token or job.status!='running':raise StaleWorker('stale fencing token')
  return job
 def renew(self,jid,aid,token,lease_s=30,now=None):
  with self.S() as s:job=self._check(s,jid,aid,token);job.lease_expires=(now or time.time())+lease_s;s.commit()
 def register_result(self,jid,aid,token,result,artifact_ref=None):
  with self.S() as s:
   job=self._check(s,jid,aid,token);job.status='completed';job.result=result
   s.add(Event(job_id=jid,kind='completed',detail=artifact_ref or ''));s.commit()
 def save_tool_result(self,jid,tool_id,status,output=''):
  with self.S() as s:
   if not s.get(ToolResult,tool_id):s.add(ToolResult(id=tool_id,job_id=jid,status=status,output=output));s.commit()
 def tool_result(self,tool_id):
  with self.S() as s:
   r=s.get(ToolResult,tool_id);return None if not r else (r.status,r.output)
 def recover_expired(self,now=None):
  now=now or time.time();recovered=[]
  with self.S() as s:
   for job in s.scalars(select(Job).where(Job.status=='running',Job.lease_expires<=now)):
    job.status='queued';job.lease_owner=None;recovered.append(job.id);s.add(Event(job_id=job.id,kind='recovered'))
   s.commit()
  return recovered
 # Ledger: append-only API; amounts in cents to avoid float drift.
 def ledger_add(self,kind,amount,jid=None,aid=None,note=''):
  with self.S() as s:s.add(LedgerEntry(kind=kind,amount_cents=amount,job_id=jid,attempt_id=aid,note=note));s.commit()
 def ledger_totals(self):
  with self.S() as s:
   rows=s.execute(select(LedgerEntry.kind,func.sum(LedgerEntry.amount_cents)).group_by(LedgerEntry.kind)).all();return {k:int(v) for k,v in rows}
 def reserve(self,amount,budget_cents,jid=None,aid=None):
  t=self.ledger_totals();committed=t.get('reserved',0)-t.get('released_reservation',0)+t.get('actual',0)+t.get('adjustment',0)
  if committed+amount>budget_cents:raise BudgetExceeded('budget exhausted')
  self.ledger_add('reserved',amount,jid,aid)
class ResourceManager:
 def __init__(self,max_concurrent=2,min_available_mb=512):self.max_concurrent=max_concurrent;self.min_available_mb=min_available_mb;self.active=0
 def snapshot(self):
  vm=psutil.virtual_memory();return {'ramTotal':vm.total,'ramAvailable':vm.available,'cpuPercent':psutil.cpu_percent(interval=0.1),'cpuCount':psutil.cpu_count(),'gpu':'none-detected','processes':len(psutil.pids())}
 def can_start(self,available_mb=None):
  avail=available_mb if available_mb is not None else psutil.virtual_memory().available//(1024*1024)
  return self.active<self.max_concurrent and avail>=self.min_available_mb
