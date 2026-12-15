"""AOVS-Cortex 规范词汇表（R2，DESIGN_fusion.md §25）。

lesson.pattern 的唯一合法取值域：写入端强制归一，同义变体在入口处消解，
投影匹配退化为词汇表上的精确集合运算。词汇表外模式落 custom:* 前缀
（可存可读，永不参与投影匹配）。
"""
from __future__ import annotations

# 65 张技能卡的卡片名（唯一词表主体）
CARDS = {
    # vulnerabilities/ 29
    "sql-injection", "xss", "ssrf", "idor", "broken-function-level-authorization",
    "path-traversal-lfi-rfi", "rce", "command-injection", "csrf", "xxe", "ssti",
    "insecure-deserialization", "insecure-file-uploads", "prototype-pollution",
    "race-conditions", "authentication-jwt", "business-logic", "open-redirect",
    "nosql-injection", "mass-assignment", "information-disclosure",
    "argument-injection", "http-request-smuggling", "subdomain-takeover",
    "weak-password-detection", "header-injection", "browser-security",
    "semantic-confusion", "llm-prompt-injection", "agentic-system-security",
    # cloud/ 4
    "aws", "azure", "gcp", "kubernetes",
    # analysis/ 4
    "counterevidence", "fix-verification", "severity-calibration",
    "source-aware-discovery",
    # frameworks/ 4
    "django", "fastapi", "nestjs", "nextjs",
    # protocols/ 2
    "graphql", "oauth",
    # reconnaissance/ 2
    "asset-discovery", "infrastructure-lifecycle",
    # technologies/ 7
    "active-directory", "auth0", "electron-desktop-apps", "firebase",
    "grafana-prometheus", "llm-applications", "supabase",
    # tooling/ 13
    "agent-browser", "ffuf", "httpx", "hurl", "hypothesis", "katana", "naabu",
    "nmap", "nuclei", "opengrep", "python", "sqlmap", "subfinder",
    # 標準类目 join keys
    "web", "crypto", "pwn", "reversing", "forensics", "network", "misc",
}

# 同义词 → 规范名（写入端归一表；覆盖常见中英变体与 CWE/OWASP 锚点）
SYNONYMS = {
    # XSS 家族
    "cross-site-scripting": "xss", "cross site scripting": "xss", "跨站脚本": "xss",
    "reflected-xss": "xss", "dom-xss": "xss", "dom-xss-xss": "xss",
    "cwe-79": "xss", "owasp-a03-injection": "xss",
    # SQLi 家族
    "sql": "sql-injection", "sqli": "sql-injection", "sql注入": "sql-injection",
    "blind-sql": "sql-injection", "time-based-sql": "sql-injection",
    "union-based": "sql-injection", "error-based": "sql-injection",
    "cwe-89": "sql-injection",
    # SSRF
    "server-side-request-forgery": "ssrf", "server side request forgery": "ssrf",
    "cwe-918": "ssrf",
    # RCE / command injection
    "remote-code-execution": "rce", "cwe-94": "rce", "cwe-78": "command-injection",
    "os-command-injection": "command-injection", "命令注入": "command-injection",
    "code-execution": "rce",
    # LFI / traversal
    "lfi": "path-traversal-lfi-rfi", "rfi": "path-traversal-lfi-rfi",
    "path-traversal": "path-traversal-lfi-rfi", "directory-traversal": "path-traversal-lfi-rfi",
    "file-inclusion": "path-traversal-lfi-rfi", "目录穿越": "path-traversal-lfi-rfi",
    "cwe-22": "path-traversal-lfi-rfi", "cwe-98": "path-traversal-lfi-rfi",
    # 认证/JWT
    "jwt": "authentication-jwt", "json-web-token": "authentication-jwt",
    "auth-bypass": "authentication-jwt", "authentication": "authentication-jwt",
    "alg-confusion": "authentication-jwt", "jwt-alg-confusion": "authentication-jwt",
    "cwe-347": "authentication-jwt",
    # SSTI
    "template-injection": "ssti", "server-side-template-injection": "ssti",
    "jinja2": "ssti", "jinja": "ssti",
    # 反序列化
    "deserialization": "insecure-deserialization", "java-deserialization": "insecure-deserialization",
    "pickle": "insecure-deserialization", "cwe-502": "insecure-deserialization",
    # 文件上传
    "file-upload": "insecure-file-uploads", "upload": "insecure-file-uploads",
    "cwe-434": "insecure-file-uploads",
    # XXE
    "xml-external-entity": "xxe", "cwe-611": "xxe",
    # IDOR / 访问控制
    "broken-access-control": "idor", "idor-vulnerability": "idor",
    "insecure-direct-object-reference": "idor", "bola": "idor",
    "cwe-639": "idor", "cwe-284": "broken-function-level-authorization",
    # CSRF
    "cross-site-request-forgery": "csrf", "cwe-352": "csrf",
    # 原型污染 / 竞态
    "prototype-pollution-js": "prototype-pollution", "cwe-1321": "prototype-pollution",
    "race": "race-conditions", "toctou": "race-conditions", "cwe-362": "race-conditions",
    # 业务逻辑 / 重定向 / 信息泄露
    "logic-flaw": "business-logic", "logic-bug": "business-logic",
    "redirect": "open-redirect", "cwe-601": "open-redirect",
    "info-leak": "information-disclosure", "information-leak": "information-disclosure",
    "source-code-disclosure": "information-disclosure", "cwe-200": "information-disclosure",
    # NoSQL / 赋值 / 走私 / 子域
    "mongodb-injection": "nosql-injection", "mongo": "nosql-injection",
    "cwe-943": "nosql-injection", "request-smuggling": "http-request-smuggling",
    "http-smuggling": "http-request-smuggling", "cwe-444": "http-request-smuggling",
    "subdomain-take": "subdomain-takeover",
    # 弱口令
    "brute-force": "weak-password-detection", "weak-password": "weak-password-detection",
    "password-brute": "weak-password-detection",
    # 提示注入
    "prompt-injection": "llm-prompt-injection", "prompt_injection": "llm-prompt-injection",
    # 云
    "s3": "aws", "iam": "aws", "lambda": "aws", "ec2": "aws",
    "keyvault": "azure", "arm-template": "azure",
    "service-account": "gcp", "gcs": "gcp",
    "k8s": "kubernetes", "docker-escape": "kubernetes", "pod-escape": "kubernetes",
    "rbac-bypass": "kubernetes", "container-escape": "kubernetes",
    # 框架/技术
    "express": "nestjs", "node": "nestjs", "react": "nextjs",
    "spring": "java-rce-custom", "flask": "python", "fast-api": "fastapi",
    "ldap": "argument-injection", "graphql-api": "graphql",
    "sso": "oauth", "oidc": "oauth",
    # 类目
    "web-application": "web", "cryptography": "crypto", "binary": "pwn",
    "pwnable": "pwn", "reverse": "reversing", "re": "reversing",
    "forensic": "forensics", "stego": "forensics", "steganography": "forensics",
    "osint": "misc", "sanity": "misc",
}

VOCAB = CARDS | set(SYNONYMS.values())


def normalize(pattern: str) -> str:
    """归一化到规范词汇；词表外 → custom:<slug>（永不参与投影匹配）。"""
    p = (pattern or "").strip().lower()
    p = p.replace("_", "-").replace(" ", "-")
    p = p.strip("-")
    if p in CARDS:
        return p
    if p in SYNONYMS:
        return SYNONYMS[p]
    # 变体尝试：去连字符/空格再查一次
    flat = p.replace("-", "")
    for key, val in SYNONYMS.items():
        if key.replace("-", "").replace(" ", "") == flat:
            return val
    return "custom:" + p[:60]


def is_canonical(pattern: str) -> bool:
    return pattern in VOCAB
