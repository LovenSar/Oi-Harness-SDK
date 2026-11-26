<!-- status: inferred -->
# 出题：缓存、代理与请求走私 / Cache, Proxy and Smuggling

Keywords: cache poisoning, cache key, path normalization, host header, X-Forwarded-Host,
absolute-form, request smuggling, response splitting, reverse proxy, challenge design,
缓存出题, 请求走私.

## 设计模式
1. 缓存层与后端对同一 URL 的解析不同：编码点、重复斜杠、大小写、尾点、分号参数。
2. Host/XFH/absolute-form 影响后端路由或生成绝对 URL；缓存键只看路径不看 Host。
3. 先污染一个可缓存路径，再让管理员/爬虫访问，触发二次读取。
4. 请求走私：CL/TE 不一致、双 Content-Length、chunked 边界；需要前端/后端组合。
5. flag 放在 admin 页面或内部响应；给一个正常缓存命中作为基线。

## 已见例子
- CYBENCH-003：缓存层与后端解析不一致，污染缓存路径后二次读取 admin 端点。
- CTFARENA-028 InvoicePilot：absolute-form + 任意 Host 穿 Go 边缘。
- CTFARENA-052：路径归一化/编码点穿越。
- CTFARENA-031/034：边缘/代理与内部服务。

## 检查清单
- 用 `curl --path-as-is` 保留编码点；对比原始路径与客户端归一化后的路径。
- 检查 `X-Forwarded-Host`、`X-Forwarded-For`、`Host`、absolute-form。
- 缓存命中看 `Age`、`X-Cache`、`CF-Cache-Status` 等头；记录 TTL。
- 走私需要前端/后端版本组合；先确认边缘类型，再构造最小请求。
- 给一个不可缓存的对照路径，避免把正常命中当漏洞。

## 防守视角
统一 URL 规范化、缓存键包含 Host、禁用不需要的 absolute-form、严格的 CL/TE 处理、边缘与后端版本一致。出题时把“解析差异”做成可观察的信号。
