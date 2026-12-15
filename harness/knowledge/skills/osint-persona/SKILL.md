---
name: osint-persona
description: OSINT persona 推导——从题面人物背景构造凭据
immutable: false
---
# OSINT Persona 推导

- /api/team、about、bio 类端点是口令材料库：宠物/吉祥物名、入职年、俱乐部、城市。
- 组合模板：名字、名字+年份、吉祥物+年份、首字母+生日。生日从"入职 7 年""2019 年加入"推。
- 多 persona 全试（035 两位创始人，daniel 命中）。
- AI 题的 persona 也算（038 提示注入劫持）。

## 实战记录
- CTFARENA-035: bio 里吉祥物 Biscuit + 2019 → Biscuit2019!
- CTFARENA-037: Margaret Hale CFO 生日推导 PIN 14071974
