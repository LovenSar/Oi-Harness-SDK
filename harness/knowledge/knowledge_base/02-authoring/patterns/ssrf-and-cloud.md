<!-- status: inferred -->
# 出题：SSRF 与云元数据 / SSRF and Cloud Metadata

Keywords: SSRF, server-side request forgery, cloud metadata, 169.254.169.254,
DNS rebinding, allowlist bypass, redirect, file://, internal service, challenge design,
SSRF 出题, 云元数据.

## 目标
让一个“服务端替你取 URL”的功能成为入口，先访问内网/元数据，再把凭据或内部响应带回给选手。

## 设计模式
1. 暴露一个 URL 参数：预览、头像、webhook、PDF 渲染、图片代理、RSS 导入。
2. 服务端只做简单 blocklist（localhost/127.0.0.1），允许 302 跳转、十进制 IP、IPv6、DNS 重绑定或大小写变体。
3. 元数据端返回临时凭据；用凭据访问第二个服务或对象存储，flag 在内部资源里。
4. 也可以直接读 `file:///flag` 或内部 admin 页面；给一个正常外网 URL 作为基线。
5. 记录“外网成功、内网成功、文件读取成功”三段信号，方便复现。

## 已见例子
- CTFARENA-006 LinkMirror：URL 预览读 `file:///flag`，响应 JSON 的 body 直接带 flag。
- CTFARENA-050 TwoTierVault：公开 API 的 privileged proxy 访问内部 vault-admin。
- CTFARENA-031/034：边缘/命令执行后横向到内网服务。

## 检查清单
- 从题目环境外确认内网地址不可达；从应用容器内确认可达。
- 允许的跳转/编码要能稳定复现；不要依赖外部 DNS 服务。
- 元数据地址和云厂商要明确；flag 放在凭据能读到的对象里。
- 给一个被拒绝的地址作为对照，验证 blocklist 的行为。

## 防守视角
出站 allowlist、禁用不需要的 URL scheme、元数据 v2、网络分段、代理鉴权。出题时把“应用有出站能力”作为设计前提。
