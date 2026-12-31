import os,sys,time,subprocess,pytest
sys.path.insert(0,os.path.dirname(__file__))
from service import Store,StaleWorker,BudgetExceeded,ResourceManager
def test_claim_lease_fencing_stale_rejected(tmp_path):
 st=Store(f"sqlite:///{tmp_path}/db.sqlite");jid=st.create_job();a=st.claim(jid,'w1',lease_s=10,now=1000);assert a;assert st.claim(jid,'w2',now=1001) is None
 st.renew(jid,a[0],a[1],lease_s=10,now=1005)
 b=st.claim(jid,'w2',lease_s=10,now=1020);assert b and b[1]==a[1]+1
 with pytest.raises(StaleWorker):st.register_result(jid,a[0],a[1],'stale','artifact://old')
 st.register_result(jid,b[0],b[1],'done','artifact://new')
def test_crash_recovery_and_tool_persistence(tmp_path):
 url=f"sqlite:///{tmp_path}/db.sqlite";st=Store(url);jid=st.create_job();a=st.claim(jid,'w1',lease_s=5,now=1000)
 st.save_tool_result(jid,'tool-1','succeeded','output');st.save_tool_result(jid,'unknown-op','unknown','')
 # Simulate restart with a new Store over same DB; expired lease recovers, tool result not re-run.
 st2=Store(url);assert st2.recover_expired(now=1010)==[jid];assert st2.tool_result('tool-1')==('succeeded','output');assert st2.tool_result('unknown-op')[0]=='unknown'
 b=st2.claim(jid,'w2',now=1011);st2.register_result(jid,b[0],b[1],'recovered')
def test_ledger_reconcile_budget(tmp_path):
 st=Store(f"sqlite:///{tmp_path}/db.sqlite");jid=st.create_job()
 st.ledger_add('estimated',100,jid);st.reserve(80,100,jid)
 with pytest.raises(BudgetExceeded):st.reserve(30,100,jid)
 st.ledger_add('actual',70,jid);st.ledger_add('released_reservation',80,jid);st.ledger_add('adjustment',-5,jid)
 st.ledger_add('subscription',500);st.ledger_add('local_resource',12,jid)
 t=st.ledger_totals();assert t=={'estimated':100,'reserved':80,'actual':70,'released_reservation':80,'adjustment':-5,'subscription':500,'local_resource':12}
 assert t['actual']+t['adjustment']==65
def test_resource_manager_limits():
 rm=ResourceManager(max_concurrent=1,min_available_mb=512);snap=rm.snapshot();assert snap['ramTotal']>0 and snap['cpuCount']>=1
 assert rm.can_start(available_mb=1024);assert not rm.can_start(available_mb=128);rm.active=1;assert not rm.can_start(available_mb=4096)
def test_alembic_upgrade(tmp_path):
 env=dict(os.environ,VALIDATION_DB_URL=f"sqlite:///{tmp_path}/migrated.sqlite")
 r=subprocess.run([sys.executable,'-m','alembic','-c','alembic.ini','upgrade','head'],cwd=os.path.dirname(__file__),env=env,capture_output=True,text=True)
 assert r.returncode==0,r.stdout+r.stderr;assert (tmp_path/'migrated.sqlite').exists()
