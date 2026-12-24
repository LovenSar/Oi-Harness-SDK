# Oi-CTF-Harness 第三方资源与构建依赖

## Python 包

根目录 `pyproject.toml` 定义可独立安装的 `oi-sdk`（版本 `0.2.0`），要求 Python 3.11 及以上，运行时依赖为 `httpx>=0.27`、`orjson>=3.10`、`pydantic>=2.9,<3`。开发依赖在 `harness/verification/requirements-dev.txt`，当前为 `pytest>=8` 与 `hypothesis>=6`。

## CTF 工具镜像

根目录 `compose.yaml` 只有一个 `build` profile 服务 `champion-image`，调用根目录 `Dockerfile` 构建镜像 `${REGISTRY:-local}/lovensar-agent:${VERSION:-1.0.0-rc2}`，入口仅打印提示，不启动服务。`Dockerfile` 以 `ubuntu:22.04` 为基础，安装 apt 工具（网络、逆向、取证、隐写、密码、编译、SQL/Web 扫描与 Ruby 等）、 pip 包（pwntools、python 依赖与 `playwright==1.56.0` 等）以及 gem `zsteg`，再写入离线知识库与源码。

`Dockerfile` 从 `harness/tools/vendor/` 复制以下构建资源，大体积归档在 Git 中被忽略，由交付打包脚本 `harness/tools/deployment/build_source_package.py` 随包提供：

| 文件 | 上游项目 |
| --- | --- |
| `checksec.sh` | checksec shell 工具，许可证在文件头（已入库） |
| `radare2.deb` | radare2，预编译 amd64 Debian 包 |
| `rsactftool.tgz` | RsaCtfTool |
| `nuclei.zip`、`nuclei-templates.tgz` | ProjectDiscovery nuclei 与模板 |
| `interactsh-client.zip` | ProjectDiscovery interactsh |
| `SecLists.tgz` | danielmiessler/SecLists |
| `PayloadsAllTheThings.tgz` | swisskyrepo/PayloadsAllTheThings |
| `vulhub.tgz` | vulhub/vulhub |

这些资源继承各自许可证与用途限制，应用自己的许可不覆盖第三方素材。镜像为 nuclei 与 interactsh 分别安装许可证文本，避免同名文件覆盖。镜像在 `/opt/build-info/` 记录实际安装的 Python、Debian 与 Ruby 包清单。`harness/tools/vendor/CTF_Agents_Tools/` 是另一份工具清单与离线制品目录，其 `packages/`、`wordlists/` 等大文件同样不入库，见该目录 README。

构建还依赖 Ubuntu 基础镜像、apt 源（Dockerfile 中 pip 使用 `mirrors.aliyun.com` 镜像）和 Playwright 浏览器下载，并非完全离线构建；Python 与 apt 的传递版本未全部锁定，同一源码在不同时间重建可能得到不同镜像。

## 交付校验

根目录 `MANIFEST.json` 记录 `harness/tools/verify_package.py` 遍历到的文件 SHA-256。修改或删除已登记文件后需同步更新该清单，并用 `python harness/tools/verify_package.py` 复核。`MANIFEST.json` 只校验内容完整性，不证明来源或镜像安全。

## 许可证

根目录 `LICENSE` 为仓库自有代码的 MIT 许可证。第三方素材的归属与许可汇总在根目录 `THIRD_PARTY_NOTICES.md`。
