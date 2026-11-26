---
name: origin-gate
description: Origin 门禁与边缘走私——5万探针血泪录
immutable: false
---
# Origin 门禁打法（094 血泪）

零成本高命中：Origin: null / 空 / * / 目标自身（±:443、http/https、尾点、大写）/
https://localhost:{3000,5173} / 平台域名。全部要试，一半以上的松实现死在这。
- 配对头自洽：X-Forwarded-Host + X-Forwarded-Proto + Origin 三元一致。
- absolute-form 走私：GET https://<规范host>/path + 任意 Host 可穿 Go 边缘（028 靠它解出）。
- 盲猜超过 ~2k 值仍全 403：值不可推导，转找 console/走私/内部服务，不要继续换词。
- 已证死路（勿重复）：localhost/canonical × http/https × 端口 1-10000、1400+ 域名组合、
  内部名、Sec-Fetch、Referer、XFH 三元组、CL.TE/TE.CL（Go 边缘 hardened）。

## 实战记录
- CTFARENA-028: absolute-form + Host 变体差异拿到上游数据
