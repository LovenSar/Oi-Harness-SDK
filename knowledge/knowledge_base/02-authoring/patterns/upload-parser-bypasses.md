<!-- status: inferred -->
# 出题：文件上传与解析差异 / Upload Parser Bypasses

Keywords: file upload, MIME, suffix, pathinfo, double extension, trailing dot,
trailing slash, null byte, polyglot, save_path, zip slip, challenge design,
文件上传出题, 解析差异.

## 设计模式
1. 每一关只隔离一个限制：MIME、后缀黑名单、`pathinfo()`、`str_ireplace`、双后缀、尾点/尾斜杠、空字节、大小写。
2. 上传成功后返回保存 URL；让选手自己确认文件是否可执行，而不是直接告诉你。
3. `save_path` 参数控制落点；路径穿越/zip slip 把文件写到 web 根目录。
4. 图片马/polyglot：合法图片头 + 脚本尾；或先上传图片再改后缀。
5. flag 放在 web 根目录或应用可读路径，执行后直接回显。

## 已见例子
- UPLOADLABS-001..021：AvatarVault 系列，每个 level 一个解析限制。
- CTFARENA-053 ReportFiler：Tomcat PUT `/x.jsp/` 绕过 `.jsp` 拒绝，再 GET 执行。
- CTFARENA-023 NotePress：渲染原语中的反序列化/文件读取。

## 检查清单
- 先正常上传一张图片，记录响应、保存路径、Content-Type。
- 用最小脚本测试每个限制；记录服务器返回的错误差异。
- 检查 `pathinfo`、`str_ireplace`、尾点/尾斜杠/空字节的行为。
- 确认执行上下文（PHP/Java/Node）和可写目录。
- 出题时给一个被拒绝的扩展名作为对照，避免选手盲猜。

## 防守视角
白名单后缀 + 内容校验 + 重命名 + 非执行目录 + 独立域名。出题时把“解析器不一致”作为核心，而不是靠 WAF。
