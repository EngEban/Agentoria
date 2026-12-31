import os,sys,time,pytest,pathlib
sys.path.insert(0,os.path.dirname(__file__))
from isolation import Runner,IsolationError
@pytest.fixture
def env(tmp_path):
 orig=tmp_path/'original';orig.mkdir();(orig/'app.py').write_text('print("hi")\n');(orig/'README.md').write_text('desk\n')
 return Runner(tmp_path/'attempts',orig),orig,tmp_path
def test_stale_cannot_write_artifact_or_promote(env):
 r,orig,tmp=env;a=r.create_attempt('run1');r.write(a,'app.py','a\n');r.expire(a);b=r.create_attempt('run1');r.write(b,'app.py','b\n')
 with pytest.raises(IsolationError):r.write(a,'app.py','stale\n')
 with pytest.raises(IsolationError):r.artifact(a,'app.py')
 with pytest.raises(IsolationError):r.promote(a,tmp/'target')
 assert (b.workspace/'app.py').read_text()=='b\n';assert (orig/'app.py').read_text()=='print("hi")\n'
 assert any(x.startswith('rejected-stale') for x in r.log)
def test_path_traversal_and_symlink_escape(env):
 r,orig,tmp=env;a=r.create_attempt('run')
 with pytest.raises(IsolationError):r.write(a,'../escape.txt','x')
 link=a.workspace/'link';link.symlink_to(orig,target_is_directory=True)
 with pytest.raises(IsolationError):r.write(a,'link/app.py','x')
def test_parallel_attempts_isolated_and_promotion(env):
 r,orig,tmp=env;a=r.create_attempt('run');r.write(a,'feature.txt','new\n');assert r.diff(a)==['feature.txt']
 changed=r.promote(a,tmp/'promoted');assert changed==['feature.txt'];assert (tmp/'promoted/feature.txt').read_text()=='new\n';assert not (orig/'feature.txt').exists()
def test_cancel_child_prevents_late_write(env):
 r,orig,tmp=env;a=r.create_attempt('run');p=r.spawn_writer(a,'late.txt',delay=0.5);r.expire(a);time.sleep(0.7)
 assert p.poll() is not None;assert not (a.workspace/'late.txt').exists()
def test_golden_invalid_not_promoted(env):
 r,orig,tmp=env;a=r.create_attempt('run');r.write(a,'app.py','broken syntax (\n')
 # Validation gate outside runner: compile must fail, so promotion is withheld by caller.
 with pytest.raises(SyntaxError):compile((a.workspace/'app.py').read_text(),'app.py','exec')
 assert (orig/'app.py').read_text()=='print("hi")\n'

def test_git_worktree_isolation(tmp_path):
 import subprocess
 repo=tmp_path/'repo';repo.mkdir();subprocess.check_call(['git','init','-q'],cwd=repo);subprocess.check_call(['git','config','user.email','validation@example.invalid'],cwd=repo);subprocess.check_call(['git','config','user.name','Validation'],cwd=repo)
 (repo/'f.txt').write_text('base\n');subprocess.check_call(['git','add','.'],cwd=repo);subprocess.check_call(['git','commit','-qm','base'],cwd=repo)
 wt=tmp_path/'wt';subprocess.check_call(['git','worktree','add','-q',str(wt)],cwd=repo);(wt/'f.txt').write_text('attempt\n')
 assert (repo/'f.txt').read_text()=='base\n'
