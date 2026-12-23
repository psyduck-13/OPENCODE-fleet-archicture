import hashlib,subprocess,sys
from pathlib import Path
alias=sys.argv[1]
assert alias in ('lenovo-i7','lenovo-i9')
root=Path(__file__).parent
script=root/'verified-launch.sh'
folder='llm-control-center-provision'
def remote(*args): subprocess.run(['ssh',alias,*args],check=True)
remote('mkdir','-p',folder)
subprocess.run(['scp',script,root/'install-colibri-user-service.py',alias+':'+folder+'/'],check=True)
remote('python3',folder+'/install-colibri-user-service.py','--machine',alias[-2:],'--verified-launch-script',folder+'/'+script.name,'--expected-sha256',hashlib.sha256(script.read_bytes()).hexdigest())
remote('systemctl','--user','enable','llm-colibri.service')
