# 03-awd AWD 与攻防

## 负责什么
MITRE ATT&CK 框架、Web 攻防、横向移动、驻留、检测与响应、AWD 场景。重点是攻击和防守两侧的可执行动作、数据源和边界。

## 不负责什么
- 不写单题 CTF 的完整解题过程；那属于 `01-solve`。
- 不重复二进制利用细节（Pwn/逆向/密码学实现）；链接到 `04-binary`。
- 不把 ATT&CK 技术名当具体方案；技术卡要能落到命令、检测点和数据源。

## 子目录
- `playbooks/`：AWD 攻防流程、Web 速查、横向移动、驻留、应急响应、检测工程。
- `attck/`：ATT&CK 战术/技术说明和映射；生成的完整技术卡在索引的 `awd/attack/` 下。
- `web/`：Web 漏洞、利用与防守、WAF/边缘。
- `lateral/`：SSH 隧道、SMB/RDP/WinRM、AD、凭据复用。
- `persistence/`：Web Shell、cron/systemd、服务、账号、启动项、清理。
- `detection/`：日志、数据源、检测规则、时间线、取证。
- `scenarios/`：AWD 比赛/靶场场景、flag 轮换、补丁窗口、服务检查。

## 文档要点
- 技术：ATT&CK ID、战术、平台、数据源、检测点。
- 攻击动作：前置条件、命令/请求形态、结果、失败条件。
- 防守动作：修入口、清驻留、轮换、监控；写清先后顺序。
- 证据：日志行、文件路径、进程/网络信号；不写实例地址和凭据。

## 当前内容
- `awd/attack/` 默认由 taxonomy 生成基础技术卡。传入 `--attack-full` 或提供 `knowledge_local/sources/enterprise-attack.json` 时，构建器再补充 MITRE ATT&CK v20.0 STIX 的描述、检测和平台信息；完整 STIX 属于可选输入。
- `playbooks/` 有 ATT&CK 战术地图、Web 攻防、横向移动、驻留、应急响应、检测工程，当前共 6 篇。
- `harness/knowledge/vulnerabilities/`、`protocols/`、`cloud/`、`frameworks/`、`technologies/`、`tooling/`、`reconnaissance/`、`analysis/` 等共享卡由构建器索引到 `awd/`。
- CAPEC 名称由 `harness/knowledge/taxonomy/capec.json` 生成到 `awd/capec/`；ATT&CK 生成到 `awd/attack/`。
