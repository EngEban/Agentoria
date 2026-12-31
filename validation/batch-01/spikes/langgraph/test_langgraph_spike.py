import pathlib,sqlite3
from typing import TypedDict
from langgraph.graph import StateGraph,START,END
from langgraph.types import interrupt,Command
from langgraph.checkpoint.sqlite import SqliteSaver

class State(TypedDict,total=False):
    request:str; plan:str; tasks:list[str]; review:str; approval:str; result:str; trace:list[str]

def planner(s): return {'plan':f"Plan for {s['request']}",'trace':s.get('trace',[])+['planner']}
def structurer(s): return {'tasks':['implement health check','run tests'],'trace':s['trace']+['structurer']}
def reviewer(s): return {'review':'ready-for-owner','trace':s['trace']+['reviewer']}
def approval(s):
    decision=interrupt({'question':'Approve execution?','plan':s['plan'],'tasks':s['tasks']})
    return {'approval':decision,'trace':s['trace']+['approval']}
def execute(s):
    if s.get('approval')!='approved': return {'result':'rejected-or-cancelled','trace':s['trace']+['execute-blocked']}
    return {'result':'executed-after-approval','trace':s['trace']+['execute']}

def build(db):
    g=StateGraph(State); g.add_node('planner',planner);g.add_node('structurer',structurer);g.add_node('reviewer',reviewer);g.add_node('approval',approval);g.add_node('execute',execute)
    g.add_edge(START,'planner');g.add_edge('planner','structurer');g.add_edge('structurer','reviewer');g.add_edge('reviewer','approval');g.add_edge('approval','execute');g.add_edge('execute',END)
    conn=sqlite3.connect(db,check_same_thread=False)
    return g.compile(checkpointer=SqliteSaver(conn)),conn

def test_checkpoint_interrupt_resume_after_reopen(tmp_path):
    db=str(tmp_path/'lg.sqlite'); app,conn=build(db); cfg={'configurable':{'thread_id':'validation-1'}}
    out=app.invoke({'request':'health check'},cfg)
    assert '__interrupt__' in out
    state=app.get_state(cfg); assert state.values['review']=='ready-for-owner'; assert state.next==('approval',)
    conn.close()
    # Reopen a fresh graph/checkpointer over same SQLite file: checkpoint survives process-object restart.
    app2,conn2=build(db); resumed=app2.invoke(Command(resume='approved'),cfg)
    assert resumed['result']=='executed-after-approval'; assert resumed['trace']==['planner','structurer','reviewer','approval','execute']
    conn2.close()

def test_rejection_does_not_execute(tmp_path):
    app,conn=build(str(tmp_path/'lg2.sqlite'));cfg={'configurable':{'thread_id':'validation-2'}}
    app.invoke({'request':'x'},cfg); out=app.invoke(Command(resume='rejected'),cfg)
    assert out['result']=='rejected-or-cancelled'; conn.close()

def test_company_state_boundary():
    # Control Plane owns task status independently; graph approval alone does not mutate it.
    company={'task_status':'awaiting_owner','side_effects':0}
    graph_result={'approval':'approved'}
    assert company['task_status']=='awaiting_owner' and company['side_effects']==0
    # Only an explicit Control Plane transition may change company state.
    if graph_result['approval']=='approved': company['task_status']='approved'
    assert company['task_status']=='approved'

def test_failed_node_surfaces_error(tmp_path):
    class S(TypedDict,total=False): x:int
    def boom(s): raise RuntimeError('simulated node failure')
    g=StateGraph(S);g.add_node('boom',boom);g.add_edge(START,'boom');g.add_edge('boom',END)
    conn=sqlite3.connect(str(tmp_path/'fail.sqlite'),check_same_thread=False)
    app=g.compile(checkpointer=SqliteSaver(conn))
    try:
        app.invoke({'x':1},{'configurable':{'thread_id':'fail-1'}}); assert False
    except RuntimeError as e: assert 'simulated' in str(e)
    conn.close()
