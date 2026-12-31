import sys,os,pytest
sys.path.insert(0,os.path.dirname(__file__))
from gateway import *
def test_same_request_all_providers_structured():
 g=default_gateway()
 for p in ['ollama','gemini','grok']:
  r=g.generate(p,Request('health?',structured=True)); assert r.structured['answer']=='ok'; assert r.provider==p
def test_usage_and_cost_separation():
 g=default_gateway(); assert g.generate('gemini',Request('x')).cost['kind']=='estimated'; assert g.generate('grok',Request('x')).cost['kind']=='unavailable'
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
