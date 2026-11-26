# Web 与渗透

> 目录：`03-web` ｜ 工具数：15

目录爆破、注入、反序列化、认证绕过。手工测试用 Burp，批量自动化用 sqlmap 与 ffuf，脚本化抓包用 mitmproxy。注意这是合法授权范围内的 CTF 靶场使用。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **Burp Suite** | `2026.11.1` | Web 安全主力工作台。手工改包、字典爆破、脚本扩展都在这里。Community 版免费。 |
| 2 | **OWASP ZAP** | `2026.11.11` | 免费替代 Burp 的扫描器。支持被动扫描，适合只想拿报告不手工操作的场景。 |
| 3 | **mitmproxy** | `12.3.1` | 可脚本化代理。能写 Python 脚本改包、批量重放，智能体最友好的 Web 工具。 |
| 4 | **sqlmap** | `1.10.11` | SQL 注入自动化。检测、枚举、导出数据一条命令走完。 |
| 5 | **ffuf / dirsearch / feroxbuster** | `ffuf 2.3.0 / dirsearch 0.5.0 / feroxbuster 2.13.1` | 目录与参数爆破三选二。ffuf 最灵活，dirsearch 报整，feroxbuster 速度快。 |
| 6 | **nuclei** | `3.11.1` | 模板化漏洞验证。几千个模板覆盖常见框架漏洞，扫描后直接给复现路径。 |
| 7 | **whatweb / wafw00f / nikto** | `WhatWeb 0.6.4 / wafw00f 2.4.2 / nikto 2.6.1` | 指纹识别三件套。先摸清框架再决定打哪条链，能省掉大量盲目尝试。 |
| 8 | **jwt_tool** | `2.3.0` | JWT 全套操作。算法混淆、密钥爆破、伪造签名一条命令走完。 |
| 9 | **ysoserial / ysoserial.net / PHPGGC** | `master` | 反序列化 payload 生成器。Java、.NET、PHP 三条生态各一个，按目标框架选。 |
| 10 | **marshalsec / SSRFmap / Gopherus** | `master` | JNDI 注入服务端与 SSRF 利用链生成。gopherus 能把 payload 变成可用 URL。 |
| 11 | **commix / SSTImap / XSStrike / dalfox** | `commix 4.1 / XSStrike 3.1.6 / dalfox 3.3.0` | 命令注入、模板注入、XSS 三条注入线的自动化检测与利用。 |
| 12 | **git-dumper / dvcs-ripper / flask-unsign** | `git-dumper 1.0.9 / flask-unsign 1.2.1` | 源码泄露还原与 Flask 会话伪造。泄露 .git 或 .svn 的题直接用它们还原。 |
| 13 | **chisel / ligolo-ng / proxychains-ng** | `chisel 1.13.0 / proxychains-ng 4.17` | 内网穿透与代理链。多段网络拓扑的题里，工具本身要先打通隧道。 |
| 14 | **Arjun / NoSQLMap / XXEinjector** | `Arjun 2.2.7` | 隐藏参数发现与 NoSQL、XXE 专用利用。Arjun 能找出扫描器扫不到的参数。 |
| 15 | **curl / httpie / wget** | `curl 8.x / httpie 3.x` | 手工发请求的基础。脚本化抓包改包时，它们比浏览器更好复现。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. Burp Suite `2026.11.1`

Web 安全主力工作台。手工改包、字典爆破、脚本扩展都在这里。Community 版免费。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载安装包，装 JRE 17 后运行 burpsuite.exe` |
| macOS | `brew install --cask burp-suite-community` |
| Linux | `下载 jar 后 java -jar burpsuite.jar` |

**常用命令**

```Windows
burpsuite.exe
burpsuite
java -jar burpsuite.jar
```

```Windows
java -jar burpsuite.jar
java -jar burpsuite.jar
java -jar burpsuite.jar
```

### 2. OWASP ZAP `2026.11.11`

免费替代 Burp 的扫描器。支持被动扫描，适合只想拿报告不手工操作的场景。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载安装包` |
| macOS | `brew install --cask zap` |
| Linux | `apt install zaproxy 或下载 tar 包` |

**常用命令**

```Windows
zap.bat -daemon -port 8090
zap.sh -daemon -port 8090
./zap.sh -daemon -port 8090
```

```Windows
zap-cli.py -cmd quickScan -url http://target
zap-cli.sh -cmd quickScan -url http://target
./zap-cli.sh -cmd quickScan -url http://target
```

### 3. mitmproxy `12.3.1`

可脚本化代理。能写 Python 脚本改包、批量重放，智能体最友好的 Web 工具。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install mitmproxy` |
| macOS | `brew install mitmproxy && pipx install mitmproxy` |
| Linux | `apt install mitmproxy` |

**常用命令**

```Windows
mitmweb -p 8080 --set block_global=false
mitmweb -p 8080 --set block_global=false
mitmweb -p 8080 --set block_global=false
```

```Windows
mitmdump -s script.py -p 8080
mitmdump -s script.py -p 8080
mitmdump -s script.py -p 8080
```

```Windows
mitmproxy --mode reverse:http://target:8080@8081
mitmproxy --mode reverse:http://target:8080@8081
mitmproxy --mode reverse:http://target:8080@8081
```

### 4. sqlmap `1.10.11`

SQL 注入自动化。检测、枚举、导出数据一条命令走完。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install sqlmap` |
| macOS | `brew install sqlmap && pipx install sqlmap` |
| Linux | `apt install sqlmap` |

**常用命令**

```Windows
sqlmap -u "http://target/?id=1" --batch --dbs
sqlmap -u "http://target/?id=1" --batch --dbs
sqlmap -u "http://target/?id=1" --batch --dbs
```

```Windows
sqlmap -u "http://target/?id=1" -p id --dbs --dump
sqlmap -u "http://target/?id=1" -p id --dbs --dump
sqlmap -u "http://target/?id=1" -p id --dbs --dump
```

```Windows
sqlmap -r req.txt --level 3 --risk 2 --batch
sqlmap -r req.txt --level 3 --risk 2 --batch
sqlmap -r req.txt --level 3 --risk 2 --batch
```

### 5. ffuf / dirsearch / feroxbuster `ffuf 2.3.0 / dirsearch 0.5.0 / feroxbuster 2.13.1`

目录与参数爆破三选二。ffuf 最灵活，dirsearch 报整，feroxbuster 速度快。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install feroxbuster && pip install dirsearch` |
| macOS | `brew install feroxbuster && pip3 install dirsearch` |
| Linux | `apt install feroxbuster && pip3 install dirsearch` |

**常用命令**

```Windows
ffuf -u http://target/FUZZ -w words.txt -mc 200,301 -fc 404
ffuf -u http://target/FUZZ -w words.txt -mc 200,301 -fc 404
ffuf -u http://target/FUZZ -w words.txt -mc 200,301 -fc 404
```

```Windows
dirsearch -u http://target -w words.txt
dirsearch -u http://target -w words.txt
dirsearch -u http://target -w words.txt
```

```Windows
feroxbuster -u http://target -w words.txt
feroxbuster -u http://target -w words.txt
feroxbuster -u http://target -w words.txt
```

### 6. nuclei `3.11.1`

模板化漏洞验证。几千个模板覆盖常见框架漏洞，扫描后直接给复现路径。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install nuclei` |
| macOS | `brew install nuclei` |
| Linux | `apt install nuclei` |

**常用命令**

```Windows
nuclei -u http://target -severity critical,high
nuclei -u http://target -severity critical,high
nuclei -u http://target -severity critical,high
```

```Windows
nuclei -l hosts.txt -t cves/ -o result.txt
nuclei -l hosts.txt -t cves/ -o result.txt
nuclei -l hosts.txt -t cves/ -o result.txt
```

```Windows
nuclei -u http://target -t mytemplate.yaml -debug
nuclei -u http://target -t mytemplate.yaml -debug
nuclei -u http://target -t mytemplate.yaml -debug
```

### 7. whatweb / wafw00f / nikto `WhatWeb 0.6.4 / wafw00f 2.4.2 / nikto 2.6.1`

指纹识别三件套。先摸清框架再决定打哪条链，能省掉大量盲目尝试。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install whatweb && choco install nikto && pip install wafw00f` |
| macOS | `brew install whatweb nikto && pipx install wafw00f` |
| Linux | `apt install whatweb nikto && pipx install wafw00f` |

**常用命令**

```Windows
whatweb -a 3 http://target
whatweb -a 3 http://target
whatweb -a 3 http://target
```

```Windows
wafw00f http://target
wafw00f http://target
wafw00f http://target
```

```Windows
nikto -h http://target
nikto -h http://target
nikto -h http://target
```

### 8. jwt_tool `2.3.0`

JWT 全套操作。算法混淆、密钥爆破、伪造签名一条命令走完。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `git clone https://github.com/ticarpi/jwt_tool && python jwt_tool.py` |
| macOS | `git clone https://github.com/ticarpi/jwt_tool && python3 jwt_tool.py` |
| Linux | `git clone https://github.com/ticarpi/jwt_tool && python3 jwt_tool.py` |

**常用命令**

```Windows
python jwt_tool.py token.jwt -T -d wordlist.txt
python3 jwt_tool.py token.jwt -T -d wordlist.txt
python3 jwt_tool.py token.jwt -T -d wordlist.txt
```

```Windows
python jwt_tool.py token.jwt -X k -pk public.pem -S secret
python3 jwt_tool.py token.jwt -X k -pk public.pem -S secret
python3 jwt_tool.py token.jwt -X k -pk public.pem -S secret
```

```Windows
python jwt_tool.py token.jwt -X a -T
python3 jwt_tool.py token.jwt -X a -T
python3 jwt_tool.py token.jwt -X a -T
```

### 9. ysoserial / ysoserial.net / PHPGGC `master`

反序列化 payload 生成器。Java、.NET、PHP 三条生态各一个，按目标框架选。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `git clone https://github.com/frohoff/ysoserial && java -jar ysoserial-master\build\ysoserial-all.jar` |
| macOS | `brew install --cask java && git clone https://github.com/frohoff/ysoserial && java -jar ysoserial-master/build/ysoserial-all.jar` |
| Linux | `apt install default-jre && git clone https://github.com/frohoff/ysoserial && java -jar ysoserial-master/build/ysoserial-all.jar` |

**常用命令**

```Windows
java -jar ysoserial-all.jar CommonsCollections1 > payload.bin
java -jar ysoserial-all.jar CommonsCollections1 > payload.bin
java -jar ysoserial-all.jar CommonsCollections1 > payload.bin
```

```Windows
php phpggc.php -l | more
php phpggc.php -l | less
php phpggc.php -l | less
```

### 10. marshalsec / SSRFmap / Gopherus `master`

JNDI 注入服务端与 SSRF 利用链生成。gopherus 能把 payload 变成可用 URL。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `git clone https://github.com/Loginsoft/marshalsec && mvn clean package` |
| macOS | `git clone https://github.com/Loginsoft/marshalsec && mvn clean package` |
| Linux | `git clone https://github.com/Loginsoft/marshalsec && mvn clean package` |

**常用命令**

```Windows
java -jar marshalsec.jar -a http://target/
java -jar marshalsec.jar -a http://target/
java -jar marshalsec.jar -a http://target/
```

```Windows
python SSRFmap.py -u http://target/?url=xxx
python3 SSRFmap.py -u http://target/?url=xxx
python3 SSRFmap.py -u http://target/?url=xxx
```

```Windows
python3 gopherus.py --exploit redis
python3 gopherus.py --exploit redis
python3 gopherus.py --exploit redis
```

### 11. commix / SSTImap / XSStrike / dalfox `commix 4.1 / XSStrike 3.1.6 / dalfox 3.3.0`

命令注入、模板注入、XSS 三条注入线的自动化检测与利用。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install commix && pip install dalfox` |
| macOS | `pip3 install commix && pip3 install dalfox && git clone https://github.com/phucksec/Jinja2-AST && git clone https://github.com/epineph1/..` |
| Linux | `pip3 install commix && pip3 install dalfox && git clone https://github.com/diego-treitos/linux-smart-enumeration` |

**常用命令**

```Windows
commix -u "http://target/?id=1" --batch
commix -u "http://target/?id=1" --batch
commix -u "http://target/?id=1" --batch
```

```Windows
dalfox url http://target/search
dalfox url http://target/search
dalfox url http://target/search
```

```Windows
python3 xsstrike.py -u http://target
python3 xsstrike.py -u http://target
python3 xsstrike.py -u http://target
```

### 12. git-dumper / dvcs-ripper / flask-unsign `git-dumper 1.0.9 / flask-unsign 1.2.1`

源码泄露还原与 Flask 会话伪造。泄露 .git 或 .svn 的题直接用它们还原。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install flask-unsign && git clone https://github.com/arthaud/git-dumper` |
| macOS | `pip3 install flask-unsign && git clone https://github.com/arthaud/git-dumper` |
| Linux | `pip3 install flask-unsign && git clone https://github.com/arthaud/git-dumper` |

**常用命令**

```Windows
python git_dumper.py http://target/.git/ out
python3 git_dumper.py http://target/.git/ out
python3 git_dumper.py http://target/.git/ out
```

```Windows
flask-unsign --unsign --cookie "session=xxx" --wordlist words.txt
flask-unsign --unsign --cookie "session=xxx" --wordlist words.txt
flask-unsign --unsign --cookie "session=xxx" --wordlist words.txt
```

```Windows
flask-unsign --sign --cookie "session=xxx" --secret "s3cr3t"
flask-unsign --sign --cookie "session=xxx" --secret "s3cr3t"
flask-unsign --sign --cookie "session=xxx" --secret "s3cr3t"
```

### 13. chisel / ligolo-ng / proxychains-ng `chisel 1.13.0 / proxychains-ng 4.17`

内网穿透与代理链。多段网络拓扑的题里，工具本身要先打通隧道。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install chisel && 下载 ligolo 官方包` |
| macOS | `brew install chisel && go install -v github.com/gmhackers/ligolo-ng/v2/cmd/ligolo-proxy@latest` |
| Linux | `apt install chisel proxychains4 && go install -v github.com/gmhackers/ligolo-ng/v2/cmd/ligolo-proxy@latest` |

**常用命令**

```Windows
chisel server --reverse -p 8080
chisel server --reverse -p 8080
chisel server --reverse -p 8080
```

```Windows
chisel client 10.0.0.5:8080 R:socks
chisel client 10.0.0.5:8080 R:socks
chisel client 10.0.0.5:8080 R:socks
```

```Windows
proxychains4 curl http://internal/
proxychains4 curl http://internal/
proxychains4 curl http://internal/
```

### 14. Arjun / NoSQLMap / XXEinjector `Arjun 2.2.7`

隐藏参数发现与 NoSQL、XXE 专用利用。Arjun 能找出扫描器扫不到的参数。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install arjun` |
| macOS | `pip3 install arjun` |
| Linux | `pip3 install arjun` |

**常用命令**

```Windows
arjun -u http://target/api -m GET,POST --stable
arjun -u http://target/api -m GET,POST --stable
arjun -u http://target/api -m GET,POST --stable
```

```Windows
python nosqlmap.py -u http://target/?id=1
python3 nosqlmap.py -u http://target/?id=1
python3 nosqlmap.py -u http://target/?id=1
```

### 15. curl / httpie / wget `curl 8.x / httpie 3.x`

手工发请求的基础。脚本化抓包改包时，它们比浏览器更好复现。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install curl && pip install httpie` |
| macOS | `brew install curl httpie` |
| Linux | `apt install curl && pip3 install httpie` |

**常用命令**

```Windows
curl -X POST -d "user=a&pass=b" http://target/login
http POST http://target/login user=a pass=b
http POST http://target/login user=a pass=b
```

```Windows
curl -H "Cookie: session=xxx" http://target/flag
curl -H "Cookie: session=xxx" http://target/flag
curl -H "Cookie: session=xxx" http://target/flag
```

```Windows
curl -o out.html -w "%{http_code} %{size_download}" http://target
curl -o out.html -w "%{http_code} %{size_download}" http://target
curl -o out.html -w "%{http_code} %{size_download}" http://target
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| Hydra | `9.2` | `hydra_9.2-1ubuntu1_amd64.deb` | 259.6 KB | dpkg -i + apt -f install | Ubuntu 22.04 官方二进制包 |
| Hydra-source | `9.7` | `thc-hydra-v9.7.tar.gz` | 779.6 KB | ./configure && make | 新版源码；离线编译需 libssl-dev 等 |
| sqlmap | `1.10` | `sqlmap-1.10.tar.gz` | 6.9 MB | /opt/sqlmap | SQL 注入自动化 |
| ffuf | `2.3.0` | `ffuf_2.3.0_linux_amd64.tar.gz` | 4.2 MB | /usr/local/bin/ffuf | 目录与参数爆破 |
| feroxbuster | `2.13.1` | `x86_64-linux-feroxbuster.tar.gz` | 4.8 MB | /usr/local/bin/feroxbuster | 递归内容发现 |
| gobuster | `3.8.2` | `gobuster_Linux_x86_64.tar.gz` | 3.6 MB | /usr/local/bin/gobuster | 目录/DNS/VHost 爆破 |
| nuclei | `3.11.1` | `nuclei_3.11.1_linux_amd64.zip` | 44.0 MB | /usr/local/bin/nuclei | 模板化漏洞验证 |
| nuclei-templates | `10.5.2` | `nuclei-templates-v10.5.2.tar.gz` | 9.6 MB | /opt/nuclei-templates | 模板快照，nuclei -t 指向此目录 |
| WhatWeb | `0.6.4` | `WhatWeb-v0.6.4.tar.gz` | 3.5 MB | /opt/ctf-tools/whatweb-src/WhatWeb-0.6.4 | Web 指纹识别 |
| nikto | `2.6.1` | `nikto-2.6.1.tar.gz` | 404.5 KB | /opt/ctf-tools/nikto-src/nikto-2.6.1 | Web 服务器扫描 |
| jwt_tool | `2.3.0` | `jwt_tool-v2.3.0.tar.gz` | 38.6 KB | /opt/ctf-tools/jwt_tool-src/jwt_tool-2.3.0 | JWT 篡改与爆破 |
| ysoserial | `0.0.6` | `ysoserial-all.jar` | 56.8 MB | java -jar | Java 反序列化 payload |
| phpggc | `master` | `phpggc-master.tar.gz` | 90.7 KB | /opt/ctf-tools/phpggc-src/phpggc-master | PHP 反序列化链 |
| marshalsec | `master` | `marshalsec-master.tar.gz` | 434.3 KB | mvn package（需 Maven 本地仓） | JNDI/LDAP 注入服务端 |
| commix | `4.1` | `commix-v4.1.tar.gz` | 221.5 KB | /opt/ctf-tools/commix-src/commix-4.1 | 命令注入自动化 |
| SSRFmap | `master` | `SSRFmap-master.tar.gz` | 4.3 MB | /opt/ctf-tools/SSRFmap-src/SSRFmap-master | SSRF 探测 |
| Gopherus | `master` | `Gopherus-master.tar.gz` | 256.9 KB | /opt/ctf-tools/Gopherus-src/Gopherus-master | gopher 协议利用 |
| XSStrike | `3.1.6` | `XSStrike-3.1.6.tar.gz` | 50.4 KB | /opt/ctf-tools/XSStrike-src/XSStrike-3.1.6 | XSS 扫描与验证 |
| dalfox | `3.3.0` | `dalfox-v3.3.0-linux-x86_64.tar.gz` | 6.8 MB | /usr/local/bin/dalfox | XSS 扫描器 |
| Arjun | `2.2.7` | `Arjun-2.2.7.tar.gz` | 138.1 KB | pip install | 隐藏参数发现 |
| NoSQLMap | `0.5` | `NoSQLMap-0.5.tar.gz` | 31.2 KB | /opt/ctf-tools/NoSQLMap-src/NoSQLMap-0.5 | NoSQL 注入 |
| git-dumper | `1.0.9` | `git-dumper-1.0.9.tar.gz` | 8.6 KB | pip install | 泄露 .git 还原 |
| dvcs-ripper | `master` | `dvcs-ripper-master.tar.gz` | 17.4 KB | /opt/dvcs-ripper | SVN/Hg 等泄露还原 |
| flask-unsign | `master` | `Flask-Unsign-master.tar.gz` | 15.6 KB | pip install | Flask session 解密与伪造 |
| chisel | `1.12.0` | `chisel_1.12.0_linux_amd64.gz` | 4.5 MB | /usr/local/bin/chisel | HTTP 隧道 |
| ligolo-ng-proxy | `0.9.2` | `ligolo-ng_proxy_0.9.2_linux_amd64.tar.gz` | 7.6 MB | /usr/local/bin/ligolo-proxy | 内网隧道服务端 |
| ligolo-ng-agent | `0.9.2` | `ligolo-ng_agent_0.9.2_linux_amd64.tar.gz` | 2.9 MB | /opt/ctf-tools/ligolo-agent | 内网隧道 agent |
| proxychains-ng | `4.17` | `proxychains-ng-4.17.tar.xz` | 44.2 KB | 源码编译；镜像内优先 apt install proxychains4 | 代理链 |
| dirsearch | `0.5.0` | `dirsearch-v0.5.0.tar.gz` | 364.0 KB | pip install -r requirements.txt | 目录爆破 |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/03-web.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/03-web.txt
```

```text
-r 00-base.txt
mitmproxy>=12.0
sqlmap>=1.10
dirsearch>=0.5
wafw00f>=2.4
arjun>=2.2
git-dumper>=1.0
flask-unsign>=1.2
pyjwt>=2.8
pyopenssl>=24.0
tldextract>=5.0
paramiko>=3.4
couchdb>=1.2
pymongo>=4.0
pbkdf2>=1.1
httplib2>=0.22
ipcalc>=1.0
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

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

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
