"""Show the local privileged dashboard URL only on an explicit exec."""
import json,os
from pathlib import Path
p=Path(os.getenv('AOVS_DATA','/data'))/'runtime'/'local-access.json'
print(json.loads(p.read_text('utf-8'))['url'])
