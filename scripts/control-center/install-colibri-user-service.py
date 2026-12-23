#!/usr/bin/env python3
"""Run ON the selected Lenovo. Install a reviewed launch script without guessing flags.
Never starts/stops existing processes and never changes models or credentials.
"""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--machine',choices=('i7','i9'),required=True)
parser.add_argument('--verified-launch-script',type=Path,required=True)
parser.add_argument('--expected-sha256',required=True)
args=parser.parse_args()
expected_home=Path('/home/prateek-srivastava' if args.machine=='i7' else '/home/dum-e')
if Path.home()!=expected_home: parser.error('Run as the designated Lenovo account')
repo=expected_home/'LLM-Backends/colibri'; model=expected_home/'colibri-models/qwen36-35b'; key=expected_home/'.config/colibri/api.key'
for path in (repo,model,key):
    if not path.exists(): parser.error('Required repository, model directory or credential reference is missing')
source=args.verified_launch_script.resolve()
if not source.is_file() or source.stat().st_uid!=os.getuid(): parser.error('Launch script must be owned by this account')
content=source.read_bytes()
if hashlib.sha256(content).hexdigest()!=args.expected_sha256.lower(): parser.error('Reviewed launch script hash does not match')
if not content.startswith(b'#!'): parser.error('Launch script requires a shebang')
# The caller must review backend, model, context and key-file reference before supplying hash.
# Do not inspect or print credential content, and never copy a running command line.
base=expected_home/'.local/libexec/llm-control-center'; base.mkdir(parents=True,exist_ok=True)
launch=base/'colibri-launch'
if launch.exists() and launch.read_bytes()!=content: parser.error('Existing managed launcher differs; review it before replacing manually')
if not launch.exists():
    launch.write_bytes(content); launch.chmod(0o700)
wrapper=base/'colibri-managed-start'
wrapper_content="#!/usr/bin/env python3\nimport os, socket\nfrom pathlib import Path\nsock=socket.socket()\nsock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\ntry:\n    sock.bind(('0.0.0.0',8000))\nexcept OSError:\n    raise SystemExit('Colibri port already occupied; refusing duplicate startup')\nfinally:\n    sock.close()\nlaunch=Path(__file__).with_name('colibri-launch')\nos.execv(str(launch),[str(launch)])\n"
if wrapper.exists() and wrapper.read_text()!=wrapper_content: parser.error('Existing startup guard differs; refusing to overwrite')
if not wrapper.exists(): wrapper.write_text(wrapper_content); wrapper.chmod(0o700)
unit_dir=expected_home/'.config/systemd/user'; unit_dir.mkdir(parents=True,exist_ok=True)
unit=unit_dir/'llm-colibri.service'
body=f'''[Unit]
Description=LLM Control Center managed Colibri ({args.machine})
After=network-online.target

[Service]
Type=simple
WorkingDirectory={repo}
ExecStart={wrapper}
Restart=on-failure
RestartSec=5
KillMode=control-group
TimeoutStopSec=45
UMask=0077
NoNewPrivileges=true
StandardOutput=null
StandardError=null

[Install]
WantedBy=default.target
'''
if unit.exists() and unit.read_text()!=body: parser.error('Existing unit differs; refusing to overwrite')
if not unit.exists(): unit.write_text(body); unit.chmod(0o600)
subprocess.run(['systemctl','--user','daemon-reload'],check=True)
print('Installed designated user service. No existing process was stopped, and no service was started or enabled.')
print('Verify the original unmanaged server is stopped before: systemctl --user start llm-colibri.service')
