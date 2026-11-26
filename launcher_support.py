"""Prepare bounded attachment downloads before starting any untrusted solver."""
import http.client
from pathlib import Path
from urllib.parse import quote

from http_support import request_bytes
from runtime_support import redact


def download_attachments(challenge_id, attachments, destination, base_url, token, competition):
    """Return an explicit source-to-file map; two source names never overwrite."""
    if not isinstance(attachments, list):
        raise ValueError('challenge attachments must be a list')
    destination=Path(destination)
    destination.mkdir(parents=True,exist_ok=True)
    records=[]
    for attachment in attachments[:20]:
        name=attachment.get('name') if isinstance(attachment,dict) else attachment
        record={'name':name if isinstance(name,str) else '', 'status':'failed'}
        records.append(record)
        try:
            if not isinstance(name,str) or not name or len(name)>2000:
                raise ValueError('invalid attachment name')
            basename=name.replace('\\','/').rsplit('/',1)[-1]
            if basename in {'','.','..'} or '\x00' in basename:
                raise ValueError('invalid attachment basename')
            url=(base_url.rstrip('/')+'/api/v1/challenges/'+quote(challenge_id,safe='')
                 +'/attachments/'+quote(name,safe='')+'?competition_id='+quote(competition,safe=''))
            raw=request_bytes(url,token,timeout=60,maximum=32*1024*1024)
            # Exclusive creation also refuses symlinks and pre-existing files.
            path=destination/basename
            stem,suffix=path.stem,path.suffix
            for index in range(1,1001):
                try:
                    stream=path.open('xb')
                except FileExistsError:
                    path=destination/(stem+'-'+str(index+1)+suffix)
                    continue
                try:
                    with stream:
                        stream.write(raw)
                    path.chmod(0o644)
                except OSError:
                    path.unlink(missing_ok=True)
                    raise
                break
            else:
                raise ValueError('too many attachment filename collisions')
            record.update(status='downloaded',path=path.name,bytes=len(raw))
        except (OSError,ValueError,http.client.HTTPException) as exc:
            record['error']=redact(str(exc),(token,))[:300]
    if len(attachments)>20:
        records.append({'status':'omitted','count':len(attachments)-20,'reason':'20 attachment limit'})
    return records
