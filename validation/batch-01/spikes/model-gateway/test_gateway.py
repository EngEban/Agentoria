import sys,os,pytest
sys.path.insert(0,os.path.dirname(__file__))
from gateway import *
def test_same_request_all_providers_structured():
 g=default_gateway()
 for p in ['ollama','gemini','grok']:
  r=g.generate(p,Request('health?',structured=True)); assert r.structured['answer']=='ok'; assert r.provider==p
def test_usage_and_cost_separation():
 g=default_gateway()
 assert g.generate('gemini',Request('x')).cost['kind']=='unavailable'
 assert g.generate('grok',Request('x')).cost['kind']=='unavailable'
 assert g.generate('grok',Request('x')).usage is None
def test_privacy_blocks_sensitive_cloud():
 g=default_gateway()
 with pytest.raises(ProviderError): g.generate('gemini',Request('secret-data',classification='sensitive'))
 assert g.generate('ollama',Request('secret-data',classification='sensitive')).text=='ok'
def test_fallback_cannot_bypass_classification():
 g=default_gateway(); g.adapters['ollama'].fail=True
 with pytest.raises(ProviderError): g.generate('ollama',Request('s',classification='sensitive'),fallback='gemini')
def test_retryable_failure_and_fallback_public():
 g=default_gateway(); g.adapters['gemini'].fail=True
 assert g.generate('gemini',Request('x'),fallback='grok').provider=='grok'

def test_timeout_honored_and_fallback_allowed():
 import time
 g=default_gateway();g.adapters['gemini'].delay_s=2
 start=time.time()
 with pytest.raises(ProviderError) as e:g.generate('gemini',Request('x',timeout_s=0.1))
 assert e.value.kind=='timeout' and time.time()-start<1
 # Deadline is end-to-end: a primary that consumed it leaves no fallback time.
 with pytest.raises(ProviderError) as e2:
  g.generate('gemini',Request('x',timeout_s=0.1),fallback='grok')
 assert e2.value.kind=='timeout' and time.time()-start<1

def test_non_retryable_no_fallback():
 g=default_gateway();a=g.adapters['gemini'];a.fail=True;a.fail_kind='non_retryable'
 with pytest.raises(ProviderError) as e:g.generate('gemini',Request('x'),fallback='grok')
 assert e.value.kind=='non_retryable' and not e.value.retryable

def test_unsupported_tool_calling():
 g=default_gateway()
 assert all(not a.tool_calling for a in g.adapters.values())
 with pytest.raises(UnsupportedCapability):
  g.generate('gemini',Request('x',tools=[{'name':'search'}]),fallback='grok')

def test_estimated_cost_only_with_price():
 a=Adapter('priced','m',True,False,None,{'public'},price_per_1k_input=1.0,price_per_1k_output=2.0,currency='USD',price_date='2026-12-31',price_source='test-fixture')
 r=Gateway([a]).generate('priced',Request('x'))
 assert r.cost['kind']=='estimated' and r.cost['amount']==0.02 and r.cost['currency']=='USD'

def test_gateway_adversarial_inputs():
 import math
 g=default_gateway()
 for bad in [0,-1,math.nan,math.inf,True]:
  with pytest.raises(ProviderError): g.generate('gemini',Request('x',timeout_s=bad))
 with pytest.raises(ProviderError): g.generate('nope',Request('x'))
 with pytest.raises(ProviderError): g.generate('gemini',Request('x'),fallback='gemini')
 with pytest.raises(ProviderError): g.generate('ollama',Request('x'*40000))
 with pytest.raises(ValueError): Gateway([g.adapters['gemini'],g.adapters['gemini']])
 a=Adapter('badprice','m',True,False,None,{'public'},price_per_1k_input=-1,price_per_1k_output=1,currency='USD',price_date='2026-12-31',price_source='t')
 assert Gateway([a]).generate('badprice',Request('x')).cost['kind']=='unavailable'
