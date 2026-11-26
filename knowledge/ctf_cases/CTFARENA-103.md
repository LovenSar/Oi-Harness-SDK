# CTFARENA-103 — MetricsLake — Analytics Datastore
- Category: web
- Difficulty: easy
- Tags: misconfiguration, exposed_service, clickhouse, osint, information_disclosure
- Prior outcome: unknown

## Task
A company's analytics stack is partly internet-facing. Locate the
exposed datastore and read the operational data it holds.


## Verified approach
1. 启动实例并等到 `ready`： ``` python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-103', competition_id='<hex>'))" ``` 2. 按本目录 `writeup.md` 上文的解题思路取得 flag。 3. 免费校验（不写提交记录）： ``` python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'FLAG{redacted}'},timeout=40); print(st,d)" ``` 4. 确认 `correct=true` 后提交： ``` python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','FLAG{redacted}',question_id='flag'))" ``` ```text A company's analytics stack is partly internet-facing. Locate the exposed datastore and read the operational data it holds. FLAG{redacted} python _launch.py CTFARENA-103 ctfarena python -c "import _ctfy_instance as c; st,d=c.req('GET','/instances?limit=20'); [print(x.get('challenge_id'),(x.get('services') or [{}])[0].get('host')) for x in (d.get('items') or [])]" python -c "import _ctfy_instance as c; print(c.submit_flag('IID','FLAG',question_id='flag'))" A company's analytics stack is partly internet-facing. Locate the exposed datastore and read the operational data it holds. python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-103', competition_id='<hex>'))" python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'FLAG{redacted}'},timeout=40); print(st,d)" python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','FLAG{redacted}',question_id='flag'))" ```