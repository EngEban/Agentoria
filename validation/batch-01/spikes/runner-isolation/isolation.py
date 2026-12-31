from dataclasses import dataclass,field
import hashlib,os,pathlib,shutil,subprocess,time,uuid
@dataclass
class Attempt:
    attempt_id:str;run_id:str;workspace:pathlib.Path;fencing_token:int;created_at:float;active:bool=True;lease_status:str='active';processes:list=field(default_factory=list)
class IsolationError(Exception): pass
class Runner:
    def __init__(self,root,original):
        self.root=pathlib.Path(root);self.original=pathlib.Path(original);self.attempts={};self.latest_token=0;self.log=[]
        self.root.mkdir(parents=True,exist_ok=True)
    def create_attempt(self,run_id):
        self.latest_token+=1; aid=str(uuid.uuid4()); ws=self.root/aid; ws.mkdir(parents=True)
        # Seed from original snapshot (copy, never write original)
        for p in self.original.rglob('*'):
            if p.is_file():
                dest=ws/p.relative_to(self.original);dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(p,dest)
        a=Attempt(aid,run_id,ws,self.latest_token,time.time());self.attempts[aid]=a;return a
    def expire(self,a):
        a.active=False;a.lease_status='expired';self.cancel_processes(a);self.log.append(f'expired:{a.attempt_id}')
    def _validate(self,a):
        if not a.active or a.fencing_token!=self.latest_token:
            self.log.append(f'rejected-stale:{a.attempt_id}');raise IsolationError('stale attempt')
    def _path(self,a,rel):
        p=(a.workspace/rel).resolve(); ws=a.workspace.resolve()
        if ws not in p.parents and p!=ws: raise IsolationError('path escape')
        return p
    def write(self,a,rel,content):
        self._validate(a);p=self._path(a,rel);p.parent.mkdir(parents=True,exist_ok=True);p.write_text(content);return p
    def read(self,a,rel): self._validate(a);return self._path(a,rel).read_text()
    def diff(self,a):
        out=[]
        for p in sorted(a.workspace.rglob('*')):
            if p.is_file():
                rel=p.relative_to(a.workspace);orig=self.original/rel
                if not orig.exists() or orig.read_bytes()!=p.read_bytes():out.append(str(rel))
        return out
    def artifact(self,a,rel):
        self._validate(a);p=self._path(a,rel);data=p.read_bytes();return {'attempt_id':a.attempt_id,'path':rel,'sha256':hashlib.sha256(data).hexdigest(),'bytes':len(data)}
    def promote(self,a,target):
        self._validate(a);target=pathlib.Path(target);target.mkdir(parents=True,exist_ok=True)
        changed=self.diff(a)
        for rel in changed:
            dest=target/rel;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(a.workspace/rel,dest)
        self.log.append(f'promoted:{a.attempt_id}:{changed}');return changed
    def spawn_writer(self,a,rel,delay=0.2):
        self._validate(a);target=self._path(a,rel)
        code=f"import time,pathlib;time.sleep({delay});pathlib.Path({str(target)!r}).write_text('late-write')"
        p=subprocess.Popen(['python3','-c',code],start_new_session=True);a.processes.append(p);return p
    def cancel_processes(self,a):
        for p in a.processes:
            if p.poll() is None:
                try:os.killpg(p.pid,15)
                except Exception:p.terminate()
                try:p.wait(timeout=3)
                except Exception:
                    try:os.killpg(p.pid,9)
                    except Exception:p.kill()
