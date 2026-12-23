"""Read existing OpenCode definitions; never persist credentials in presentation state."""
from pathlib import Path
from dataclasses import dataclass, field
import json
from orchestrator_v4 import configured_worker, load

@dataclass
class Endpoint:
    key: str
    name: str
    url: str
    model: str
    backend: str
    credential: str = field(default='', repr=False)
    error: str = ''

class EndpointRegistry:
    def __init__(self, root):
        self.root=Path(root)
        config=load(self.root/'opencode.json')
        self.endpoints={}
        for key, worker_name, name, backend in [('i7','i7','Lenovo i7','Vulkan (configured)'),('i9','i9','Lenovo i9','CPU (configured)'),('gpu2','gpu2','Lenovo GPU 2','Vulkan (configured)'),('asus','gpt-oss','ASUS','Ollama')]:
            try:
                worker=configured_worker(config,self.root,worker_name)
                endpoint=Endpoint(key,name,worker.config['settings']['baseURL'].removesuffix('/v1'),worker.model,backend,worker.key)
            except Exception as exc:
                endpoint=Endpoint(key,name,'','',backend,error=type(exc).__name__+': credential/config unavailable')
            self.endpoints[key]=endpoint
        
        # Cloud endpoints - both NVIDIA and OpenAI
        model = config.get('model', 'unavailable')
        nvidia_url = config.get('providers', {}).get('nvidia', {}).get('settings', {}).get('baseURL', 'https://integrate.api.nvidia.com/v1').rstrip('/')
        openai_url = config.get('providers', {}).get('openai', {}).get('settings', {}).get('baseURL', 'https://api.openai.com/v1').rstrip('/')
        if model.startswith('nvidia/'):
            self.endpoints['nvidia'] = Endpoint('nvidia', 'NVIDIA Nemotron', nvidia_url, model, 'NVIDIA API')
            self.endpoints['openai'] = Endpoint('openai', 'OpenAI GPT', openai_url, 'openai/gpt-6.2-sol', 'OpenCode authenticated provider')
        elif model.startswith('openai/'):
            self.endpoints['openai'] = Endpoint('openai', 'OpenAI GPT', openai_url, model, 'OpenCode authenticated provider')
            self.endpoints['nvidia'] = Endpoint('nvidia', 'NVIDIA Nemotron', nvidia_url, 'nvidia/nvidia/nemotron-3-ultra-550b-a55b', 'NVIDIA API')
        else:
            self.endpoints['nvidia'] = Endpoint('nvidia', 'NVIDIA Nemotron', nvidia_url, 'nvidia/nvidia/nemotron-3-ultra-550b-a55b', 'NVIDIA API')
            self.endpoints['openai'] = Endpoint('openai', 'OpenAI GPT', openai_url, 'openai/gpt-6.2-sol', 'OpenCode authenticated provider')
        
        # Legacy cloud endpoint for backward compatibility
        self.endpoints['cloud'] = self.endpoints['nvidia']
