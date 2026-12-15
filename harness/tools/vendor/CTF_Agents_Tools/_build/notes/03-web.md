### Hydra

- 已放入 Ubuntu 22.04 官方二进制包 `hydra_9.2-1ubuntu1_amd64.deb` 和 9.7 源码。
- 镜像内安装：

```bash
dpkg -i packages/hydra_9.2-1ubuntu1_amd64.deb
apt-get -f install -y
```

- 源码编译 9.7 需要：`libssl-dev libssh-dev libidn11-dev libpcre2-dev libgtk-3-dev libmysqlclient-dev libpq-dev libsvn-dev firebird-dev libmemcached-dev libgpg-error-dev libgcrypt20-dev`。

### Docker 与未内置

- 靶场栈（nginx、php、tomcat、spring、node、mysql、redis、mongo、vulhub）：全部用 Docker 镜像。构建时预拉并 `docker save`，断网后 `docker load`。
- Burp Suite、OWASP ZAP、Caido、xray：GUI 或授权软件，放宿主机；镜像内只保留命令行工具。
- ysoserial.net：Windows .NET 工具，放 Windows 虚拟机。
- SSTImap：上游仓库已不可用，使用 `tplmap` 或手工模板注入。
- Gopherus：上游是 Python 2 脚本，且 `scripts/PostgreSQL.py` 缩进损坏，未安装；源码保留在 `03-web/packages/Gopherus-master.tar.gz`，可在 Python 2 容器里运行。
- 完整 SecLists：只带常用子集，路径见 `00-base/wordlists/`。

### 实测用法

- Hydra `-h` 返回非 0，但输出正常；脚本里按输出判断。
- gobuster 用 `gobuster --help`，`gobuster version` 不是有效子命令。
- dalfox 用 `dalfox --version`，`dalfox version` 会被当成 URL。
- ligolo-proxy 用 `-h`，`--version` 会进入交互配置。
- ysoserial 无参数时打印 payload 列表并返回非 0。
- NoSQLMap 是交互式菜单，`--help` 不适用。
- Gopherus 未安装，见上面的原因。
