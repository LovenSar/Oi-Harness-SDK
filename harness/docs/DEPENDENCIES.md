# Oi-CTF-Harness 第三方资源与构建依赖

`harness/tools/vendor/` 中保留 Dockerfile 实际使用的资源，以保证源码交付可构建。未用的 radare2 源码压缩包不进入干净交付，保留对应 deb。资源清单与哈希在交付 MANIFEST.json 中。

| 文件 | 上游项目 |
| --- | --- |
| checksec.sh | checksec shell 工具，许可证在文件头 |
| radare2.deb | radare2，预编译 amd64 Debian 包 |
| rsactftool.tgz | RsaCtfTool |
| nuclei.zip / nuclei-templates.tgz | ProjectDiscovery nuclei 与模板 |
| interactsh-client.zip | ProjectDiscovery interactsh |
| SecLists.tgz | danielmiessler/SecLists |
| PayloadsAllTheThings.tgz | swisskyrepo/PayloadsAllTheThings |
| vulhub.tgz | vulhub/vulhub |

这些资源继承各自许可证与用途限制；应用自己的许可不覆盖第三方素材。本轮没有对所有归档的来源、历史提交或许可证兼容性作外部认证。镜像中保留上游文本许可证；nuclei 和 interactsh 的许可证分别安装，避免同名文件覆盖。

构建仍依赖 Ubuntu/Python 基础镜像、apt、PyPI/Ruby 依赖及 Playwright 浏览器下载，并非完全离线构建。当前 champion 的部分 Python/Ruby/apt 依赖没有锁定全部传递版本，因此相同源码在不同时间重建可能不同。正式发布应保存已验收的镜像 digest，后续按 digest/不可覆盖标签部署；需要可复现供应链时，再经 Linux 构建验证生成完整锁定和内部镜像源。

三个自有发布镜像为 binshao-workbench、binshao-gateway、lovensar-agent。沙箱基底固定为 python:3.12-slim，部署脚本显式拉取，执行时使用 --pull=never。必须对该基底也执行宿主镜像更新/扫描策略；它目前未锁定跨架构 digest。

工作台和 champion 镜像在 `/opt/build-info/` 保存实际安装的依赖清单。release-lock.json 保存已构建/拉取镜像的身份；它不证明镜像安全或已完成验收。

`LICENSE` 为仓库根目录各组件的 MIT 许可证；`brain/LICENSE` 是原有工作台组件的 MIT 许可证；`THIRD_PARTY_NOTICES.md` 汇总第三方素材的归属与许可。发布镜像前按实际权属和第三方许可处理。
