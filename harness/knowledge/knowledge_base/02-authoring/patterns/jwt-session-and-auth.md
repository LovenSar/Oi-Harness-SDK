<!-- status: inferred -->
# 出题：JWT、会话与认证 / JWT and Session

Keywords: JWT, session, cookie, weak secret, alg none, kid injection, OAuth,
default credentials, OSINT weak password, account merge, challenge design,
JWT 出题, 会话伪造, 弱口令.

## 设计模式
1. JWT 弱 HS256 密钥、`alg=none`、`kid` 路径注入、`jku` 指向可控 JWKS。
2. 无签名 cookie（base64 JSON）直接改 `role`/`username`/`tenant`；服务端信任客户端字段。
3. 账号合并/绑定/改邮箱流程把目标账号参数暴露；merge 后当前会话变成管理员。
4. 默认凭据、演示账号、persona 推导弱口令（姓名+年份+符号）、可预测 OTP/序号。
5. OAuth redirect_uri 校验缺失、state 缺失、token 泄露到 Referer。

## 已见例子
- CTFARENA-011 LockerBox：cookie 是 base64 JSON，改 role=admin 直接读 vault。
- CTFARENA-014 MemoMesh：登录 JSON 的 password 换成 `{"$ne":null}` 绕过。
- CTFARENA-017 GroupOne：merge 流程把当前会话并进 ops 账号。
- CTFARENA-024 KeyStream：JWT 弱密钥/租户伪造；050 TwoTierVault 也是 JWT。
- CTFARENA-025/035/036/037：弱口令、OSINT、persona 推导。

## 检查清单
- 先注册普通账号，记录自己的 token/cookie 结构和权限。
- 修改一个字段（role/user/id/tenant），对比响应；不要只改签名。
- 用 jwt.io/本地脚本验证 alg、kid、jku、过期时间。
- 对登录接口做 JSON 类型替换（字符串→对象/数组）测试。
- 给一个 admin 资源作为目标，flag 放在只有管理员能读的字段。

## 防守视角
服务端签名校验、固定 alg、密钥强度、HttpOnly/SameSite、会话吊销、MFA、账户变更二次确认。出题时把缺口放在“服务端信任客户端字段”，而不是只在客户端藏。
