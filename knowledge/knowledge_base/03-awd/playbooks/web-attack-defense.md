<!-- status: inferred -->
# AWD：Web 攻防速查 / Web Attack and Defense

Keywords: web attack defense, patch, flag rotation, WAF, service hardening, AWD,
incident response, 攻防, 补丁, 轮换, 应急.

## 攻击侧
- 认证/会话：默认口令、弱口令、JWT 弱密钥/alg=none、cookie 伪造、会话固定。
- 访问控制：IDOR/BOLA、越权角色、mass assignment、隐藏字段、旧版 API。
- 注入：SQL/NoSQL、命令、SSTI、LDAP、XPath。先确认回显/报错/时间盲注，再用第二种构造复现。
- 文件：上传后缀/MIME/路径解析、路径穿越、LFI/RFI、zip slip、反序列化。
- 服务端请求：SSRF（含云元数据、DNS rebinding）、开放重定向、代理接口。
- 逻辑：价格/数量/折扣、优惠券、合并账号、验证码/序号、竞态。
- 信息暴露：`/audit`、`/export`、`/logs`、`/metrics`、source map、`.git`、`.env`、备份文件。
- 边缘：Host/XFH、absolute-form、路径归一化、缓存键污染、请求走私。

## 防守侧
- 先修入口：具体漏洞点、旧版 API、调试端点、默认账号；不要只加 WAF。
- 轮换 flag 和凭据；检查异常读取和出站连接。
- 文件完整性：Web 根目录、上传目录、cron/systemd/authorized_keys。
- 日志：4xx/5xx 突增、异常 UA、编码路径、内部代理调用、登录失败。
- 服务检查：基线与当前响应 diff；软 404、WAF 页、503 占位页要分开。

## 排查顺序
1. 基线：`GET /`、不存在路径、登录后首页，记录 status/size/hash。
2. 指纹：Server、框架、版本、cookie、错误页。
3. 入口：robots/sitemap/swagger/openapi/graphql/.git/.env/backup。
4. 枚举：目录、参数、API 版本；软 404 用大小/哈希过滤。
5. 利用：最小请求复现；编码路径用 `curl --path-as-is`；二次构造确认。
6. 防守：修入口、清持久化、轮换、监控。

## 常见误判
- 200 不等于存在；先做软 404 基线。
- 403 可能是正向信号（入口存在但被门禁），不要直接放弃。
- WAF 拦截不等于漏洞不存在；换编码/位置/方法再试。
- 单次 payload 命中可能是巧合；第二个独立构造复现再提交。
