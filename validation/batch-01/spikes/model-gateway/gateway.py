from dataclasses import dataclass,field
import json,time
class ProviderError(Exception):
    def __init__(self,msg,retryable=False,rate_limited=False): super().__init__(msg);self.retryable=retryable;self.rate_limited=rate_limited
@dataclass
class Request:
    prompt:str; classification:str='public'; structured:bool=False; timeout_s:float=10
@dataclass
class Response:
    provider:str;model:str;text:str;structured:dict|None;usage:dict|None;latency_s:float;cost:dict
@dataclass
class Adapter:
    name:str;model:str;structured_output:bool;tool_calling:bool;context_tokens:int|None;allowed_classifications:set[str];live:bool=False;fail:bool=False
    def generate(self,req:Request)->Response:
        if req.classification not in self.allowed_classifications: raise ProviderError('classification not allowed for provider')
        if self.fail: raise ProviderError('simulated provider failure',retryable=True)
        t=time.time(); text=json.dumps({'answer':'ok','echo':req.prompt[:40]}) if req.structured else 'ok'
        structured=json.loads(text) if req.structured else None
        usage={'inputTokens':10,'outputTokens':5} if self.name!='grok' else None
        cost={'kind':'estimated','amount':None,'currency':None,'note':'price not hardcoded; verify official dated pricing'} if usage else {'kind':'unavailable','amount':None}
        return Response(self.name,self.model,text,structured,usage,round(time.time()-t,4),cost)
class Gateway:
    def __init__(self,adapters): self.adapters={a.name:a for a in adapters}
    def generate(self,provider,req,fallback=None):
        try:return self.adapters[provider].generate(req)
        except ProviderError:
            if not fallback:raise
            # Fallback must obey same classification; adapter enforces it.
            return self.adapters[fallback].generate(req)
def default_gateway():
    return Gateway([
      Adapter('ollama','installed-model-only',True,False,8192,{'public','internal','sensitive'}),
      Adapter('gemini','gemini-model-placeholder',True,True,None,{'public','internal'}),
      Adapter('grok','grok-model-placeholder',True,True,None,{'public'}),
    ])
