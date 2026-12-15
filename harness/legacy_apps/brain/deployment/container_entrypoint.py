#!/usr/bin/env python3
"""Exec one app process; Docker init and restart policy own process lifecycle."""
import os,sys
from pathlib import Path
os.umask(0o077)
root=Path(__file__).resolve().parents[1]
port=os.getenv('AOVS_INTERNAL_PORT','8765')
os.environ['AOVS_CONTAINER']='1'
cmd=[sys.executable,'-u',str(root/'app.py'),'serve','--data',os.getenv('AOVS_DATA','/data'),
     '--host','0.0.0.0','--port',port,'--public-origin',os.getenv('AOVS_PUBLIC_ORIGIN','http://127.0.0.1:8765'),'--no-browser']
os.execv(sys.executable,cmd)
