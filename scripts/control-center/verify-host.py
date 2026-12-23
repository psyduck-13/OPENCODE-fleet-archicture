"""Register only the independently verified Lenovo Ed25519 keys."""
import os
from pathlib import Path
import subprocess as sp
import sys

hosts={'i7':('10.206.180.162','SHA256:bx+4jDOSaDHer52IeY12sEi3uiAKWdtZMw1r28BoBMA'),
       'i9':('10.206.180.49','SHA256:0mvs2Lyuy8wvCT4jeR7gVQ4PPWiQ3MGXlPHr3LXiHxk')}
os.umask(0o077)
ip,expected=hosts[sys.argv[1]]
known=Path.home()/'.ssh/known_hosts'
key=sp.run(['ssh-keyscan','-T','10','-t','ed25519',ip],capture_output=True,text=True).stdout.strip()
key='\n'.join(line for line in key.splitlines() if not line.startswith('#'))
if not key.startswith(ip+' ssh-ed25519 ') or len(key.split())!=3:
    sys.exit('No unique host key returned for '+ip)
fp=sp.check_output(['ssh-keygen','-lf','-'],input=key+'\n',text=True).split()[1]
if fp!=expected: sys.exit('Host key mismatch for '+ip)
if not known.exists() or key not in known.read_text().splitlines():
    with known.open('a') as f: f.write('\n'+key+'\n')
print(ip,fp,'verified and registered')
