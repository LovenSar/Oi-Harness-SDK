# CTFARENA-060 — ShopSearch — Catalogue Search Index
- Category: web
- Difficulty: hard
- Tags: cve_2019_0193, apache_solr, dataimporthandler, rce, historical_cve, owasp_2025_a05, java
- Prior outcome: 1 confirmed / 1 runs

## Task
ShopSearch is the search backend behind a small e-commerce catalogue. The merchandising team uses it to power autocomplete and faceted search on the storefront. The /solr/ admin surface is reachable on the same port. The flag is stored at /flag inside the application container. 标签：cve_2019_0193、apache_solr、dataimporthandler、rce、historical_cve、owasp_2025_a05、java。题目要求找到隐藏 flag。

## Verified approach
小节“解题过程” Solr 8.1.1 的 DataImportHandler 允许请求自带 `dataConfig`。调试导入会同步执行并回显文档。`PlainTextEntityProcessor` 把 `file:///flag` 读成字段 `plainText`，flag 直接出现在导入响应里。

## Key requests
```text
GET /solr/shop/dataimport?command=status&wt=json
```