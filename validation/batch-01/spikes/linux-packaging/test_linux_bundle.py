import json,os,pathlib,secrets,socket,subprocess,tarfile,time,urllib.request,psutil
ROOT=pathlib.Path(__file__).resolve().parents[2]
def test_bundle_extract_start_filesystem_presence_across_restart(tmp_path):
 # NOTE: the validation backend keeps no application state, so this checks
 # filesystem presence of a data file across backend process restart --
 # it does NOT prove application-state persistence.
 tar_path=ROOT/'spikes/linux-packaging/agentoria-validation-linux-x86_64.tar.gz'
 if not tar_path.exists():
  import sys;sys.path.insert(0,str(ROOT/'scripts'))
  from build_linux_bundle import build_bundle;build_bundle()
 tar=ROOT/'spikes/linux-packaging/agentoria-validation-linux-x86_64.tar.gz'
 with tarfile.open(tar) as t:t.extractall(tmp_path,filter='data')
 base=tmp_path/'agentoria-validation';backend=base/'bin/agentoria-backend-x86_64-unknown-linux-gnu';runner=base/'bin/agentoria-runner-x86_64-unknown-linux-gnu'
 assert os.access(backend,os.X_OK) and os.access(runner,os.X_OK);assert (base/'frontend/index.html').exists()
 assert json.loads(subprocess.check_output([str(runner),'self-test'],text=True,env=dict(os.environ,TMPDIR=str(ROOT/'evidence/tmp'))))['status']=='ok'
 s=socket.socket();s.bind(('127.0.0.1',0));port=s.getsockname()[1];s.close();secret=secrets.token_urlsafe(32)
 data=base/'data/state.txt';data.write_text('persist-me')
 p=subprocess.Popen([str(backend),'--stdio-config'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env=dict(os.environ,TMPDIR=str(ROOT/'evidence/tmp')),start_new_session=True)
 try:
  p.stdin.write(json.dumps({'port':port,'sessionSecret':secret})+'\n');p.stdin.flush()
  ok=False
  for _ in range(100):
   try:
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health',timeout=1) as r:ok=json.loads(r.read())['status']=='ok'
    if ok:break
   except Exception:time.sleep(.1)
  assert ok
 finally:
  try:
   proc=psutil.Process(p.pid);tree=proc.children(recursive=True)+[proc]
   for x in reversed(tree):
    try:x.terminate()
    except psutil.NoSuchProcess:pass
   psutil.wait_procs(tree,timeout=5)
  except psutil.NoSuchProcess:pass
 assert data.read_text()=='persist-me'

 # Restart backend once more; data file must still be present afterwards.
 p2=subprocess.Popen([str(backend),'--stdio-config'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env=dict(os.environ,TMPDIR=str(ROOT/'evidence/tmp')),start_new_session=True)
 try:
  p2.stdin.write(json.dumps({'port':port,'sessionSecret':secret})+'\n');p2.stdin.flush();time.sleep(1)
 finally:
  try:
   proc=psutil.Process(p2.pid);tree=proc.children(recursive=True)+[proc]
   for x in reversed(tree):
    try:x.terminate()
    except psutil.NoSuchProcess:pass
   psutil.wait_procs(tree,timeout=5)
  except psutil.NoSuchProcess:pass
 assert data.read_text()=='persist-me'
