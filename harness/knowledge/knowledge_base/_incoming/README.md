# _incoming 新案例入口

新案例先进入这里，完成分类、脱敏和证据核对后，再移动到正式目录。不要直接把未脱敏的原始材料放进 `01-solve`/`02-authoring`/`03-awd`/`04-binary`。

## 流程
1. 建 `_incoming/<slug>/`，放入原始题面、writeup、脚本、流量、截图等。
2. 填 `TEMPLATE.md`：来源、题号、候选类别、标签、状态、证据、脱敏检查。
3. 判断唯一主类；其他类别用 `related` 链接。
4. 脱敏：flag、JWT、token、口令、私钥、实例地址、内部主机名。
5. 写正式文档到 `harness/knowledge/knowledge_base/<category>/<subcategory>/<slug>.md`，保留来源和证据。
6. 重建索引并复核；状态从 `raw`/`inferred` 升到 `verified` 需要可复现证据。

## 边界
- 原始材料可以放本目录；正式文档不复制秘密。
- 单次观察只能作为候选（`inferred`/`raw`），不要直接写成普遍规律。
- 题目身份、平台回执、运行结果要分开记录；未核验的写“未知/自报”。
- 同一对象沿用已有规范名；不要为每个案例发明新别名。
