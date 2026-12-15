# binshao disposable champion image. See harness/docs/OPERATIONS.md.
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive TERM=xterm PYTHONUNBUFFERED=1 PYTHONUTF8=1 \
    CTFY_WORK_DIR=/ctfy/work HOME=/home/agent \
    CTFY_KB_DIR=/app/knowledge \
    CTFY_KB_ROOT=/app/knowledge_local \
    CTFY_KB_INDEX=/app/knowledge_local/index/knowledge.sqlite \
    CHAMPION_RUNTIME=core

RUN apt-get update && apt-get install -y \
    netcat-openbsd curl wget nmap \
    binutils file xxd bsdmainutils binwalk \
    gdb ltrace strace \
    exiftool steghide pngcheck imagemagick \
    xfsprogs sleuthkit foremost \
    ffmpeg sox \
    tesseract-ocr tesseract-ocr-eng \
    openssl libssl-dev \
    gcc g++ make cmake \
    python3 python3-pip python3-dev \
    git jq zip unzip ca-certificates \
    libgmp-dev libmpfr-dev libeigen3-dev \
    libz3-dev \
    openssh-client sshpass \
    sqlmap ffuf gobuster \
    ruby ruby-dev \
    && rm -rf /var/lib/apt/lists/*

# ── radare2 / RsaCtfTool / checksec（vendored——构建机 github 路由不可靠）──
COPY harness/tools/vendor/rsactftool.tgz harness/tools/vendor/checksec.sh /tmp/vendor/
RUN pip3 install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple --upgrade pip setuptools wheel \
    && pip3 install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple \
    pwntools pycryptodome sympy gmpy2 requests \
    beautifulsoup4 lxml Pillow z3-solver pytesseract \
    numpy scipy capstone unicorn ropgadget tqdm flask PyJWT \
    && gem install zsteg
# radare2：官方 deb（vendor 自宿主中转；jammy 源无此包，源码编译又需现场克隆子工程）
# 分号链（||/&& 优先级坑的规避）：dpkg 可能因缺依赖失败 → apt -f 修补 → r2 -v 终验
COPY harness/tools/vendor/radare2.deb /tmp/vendor/
RUN apt-get update && apt-get install -y /tmp/vendor/radare2.deb \
    && rm -rf /var/lib/apt/lists/* /tmp/vendor/radare2.deb && r2 -v
RUN tar xzf /tmp/vendor/rsactftool.tgz -C /opt \
    && pip3 install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple /opt/RsaCtfTool \
    && install -m 755 /tmp/vendor/checksec.sh /usr/local/bin/checksec \
    && rm -rf /tmp/vendor

RUN pip3 install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple angr

# ── 离线知识库（vendored tarballs——构建机 github 路由不可靠的教训）──────
COPY harness/tools/vendor/SecLists.tgz harness/tools/vendor/PayloadsAllTheThings.tgz harness/tools/vendor/nuclei-templates.tgz harness/tools/vendor/vulhub.tgz /tmp/vendor/
RUN tar xzf /tmp/vendor/SecLists.tgz -C /opt \
    && tar xzf /tmp/vendor/PayloadsAllTheThings.tgz -C /opt \
    && tar xzf /tmp/vendor/nuclei-templates.tgz -C /opt \
    && tar xzf /tmp/vendor/vulhub.tgz -C /opt \
    && rm -rf /tmp/vendor

# ── nuclei + interactsh（vendored ProjectDiscovery 二进制）───────────────
COPY harness/tools/vendor/nuclei.zip harness/tools/vendor/interactsh-client.zip /tmp/vendor/
RUN mkdir -p /opt/licenses/nuclei /opt/licenses/interactsh \
    && unzip -p /tmp/vendor/nuclei.zip nuclei > /usr/local/bin/nuclei \
    && unzip -p /tmp/vendor/nuclei.zip LICENSE.md > /opt/licenses/nuclei/LICENSE.md \
    && unzip -p /tmp/vendor/interactsh-client.zip interactsh-client > /usr/local/bin/interactsh-client \
    && unzip -p /tmp/vendor/interactsh-client.zip LICENSE.md > /opt/licenses/interactsh/LICENSE.md \
    && chmod +x /usr/local/bin/nuclei /usr/local/bin/interactsh-client \
    && rm -rf /tmp/vendor

# ── Playwright Chromium（JS 渲染目标）───────────────────────────────────
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN pip3 install --no-cache-dir playwright==1.56.0 \
    && python3 -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/ms-playwright

COPY harness/knowledge/ /app/knowledge/
COPY knowledge_local/corpus/ /app/knowledge_local/corpus/
COPY knowledge_local/index/knowledge.sqlite /app/knowledge_local/index/knowledge.sqlite
COPY knowledge_local/manifest.json /app/knowledge_local/manifest.json
RUN python3 -c "import sqlite3; con=sqlite3.connect('/app/knowledge_local/index/knowledge.sqlite'); docs=con.execute('select count(*) from docs').fetchone()[0]; chunks=con.execute('select count(*) from chunks').fetchone()[0]; assert docs > 0 and chunks > 0, (docs, chunks); print('KB index', docs, 'docs', chunks, 'chunks')"
COPY champion_agent.py /app/agent.py
COPY agent_runtime/ /app/agent_runtime/
COPY harness/src/ /app/
COPY harness/knowledge/skills/ /app/knowledge/skills/
COPY vocabulary.py /app/vocabulary.py
COPY http_support.py /app/
COPY brain/aovs/http_transport.py /app/brain/aovs/http_transport.py
RUN mkdir -p /opt/build-info \
    && pip3 freeze --all > /opt/build-info/python-packages.txt \
    && dpkg-query -W > /opt/build-info/debian-packages.txt \
    && gem list --local > /opt/build-info/ruby-packages.txt
RUN chmod +x /app/agent.py

RUN mkdir -p /ctfy/work \
    && useradd -m -u 1000 -s /bin/bash agent \
    && chown -R agent:agent /ctfy/work /app /home/agent

USER agent
WORKDIR /ctfy/work

ENTRYPOINT ["python3", "/app/agent.py"]
