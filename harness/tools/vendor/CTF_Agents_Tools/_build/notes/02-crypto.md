### Docker 与未内置

- SageMath：使用官方镜像 `sagemath/sagemath`（约 6 GB）。构建时 `docker pull` 后 `docker save`，断网环境 `docker load`。
- cado-nfs：体积和编译成本高，按需源码编译；中小规模分解优先用已内置的 yafu 和 `gmp-ecm`。
- flatter：上游没有 release 二进制。优先用 `fpylll`；需要 flatter 时在构建机执行 `cargo install flatter`。
- John the Ripper：源码已放入。Ubuntu 22.04 的 GCC 11 可以正常编译 jumbo；Ubuntu 26.04 的 GCC 15 会因旧版 `blake2.h` 对齐检查失败，构建脚本会记录 `.build-failed` 并回退到 apt 的非 jumbo 版。非 jumbo 版不支持 `--format=raw-md5`，复杂哈希题建议在 22.04 镜像或单独容器里跑 jumbo。
- 口令字典：使用 `00-base/wordlists/passwords/`，不要在每个方向重复打包。

### 实测用法

- `yafu` 直接运行；`libecm1` 和 `gmp-ecm` 已安装。
- hashcat 在 `/opt/ctf-tools/hashcat/hashcat-8.0.0/hashcat.bin`，安装目录已设为可写，非 root 用户可直接运行。
- John：Ubuntu 22.04 的 GCC 11 可编译 jumbo；Ubuntu 26.04 的 GCC 15 会失败并回退到 apt 的非 jumbo 版，后者不支持 `--format=raw-md5`。
