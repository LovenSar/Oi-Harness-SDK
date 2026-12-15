# AI 与大模型安全

> 目录：`08-ai` ｜ 工具数：10

模型本身是题目的一部分。做 AI 题要么攻击本地模型，要么分析模型产物。推理框架、权重格式、红队工具链三层都要能本地跑。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **PyTorch / transformers** | `torch 2.15.0 / transformers 5.22.2` | 本地模型加载与推理底座。绝大多数 AI 题的起点。 |
| 2 | **llama.cpp / Ollama** | `llama.cpp b12319 / Ollama 0.40.x` | 本地模型推理。llama.cpp 走 GGUF 量化单卡，Ollama 管理模型最省事。 |
| 3 | **vLLM / safetensors / onnxruntime** | `vLLM 0.34.0 / safetensors 0.8.0 / onnxruntime 1.31.1` | 高性能推理与权重格式。safetensors 检查权重文件安全性，onnxruntime 跑导出的模型。 |
| 4 | **garak** | `0.17.1` | LLM 漏洞扫描器。提示注入、越狱、泄露等成套用例，输出可直接当题目线索。 |
| 5 | **PyRIT / promptfoo** | `PyRIT master / promptfoo 0.125.1` | 红队编排与评测。PyRIT 做多轮攻击编排，promptfoo 做批量对比测试。 |
| 6 | **foolbox / textattack / ART** | `foolbox 3.3.4 / textattack 0.3.11` | 对抗样本生成。对抗鲁棒性类题目的核心工具，能生成扰动样本验证模型。 |
| 7 | **modelscan / picklescan / fickling** | `modelscan 0.8.8 / picklescan 1.0.5 / fickling 0.1.13` | 恶意模型文件检测。PyTorch 权重是 pickle，反序列化本身就是攻击面。 |
| 8 | **lm-evaluation-harness** | `0.4.13` | 模型能力基线。判断本地模型能不能干某类活，先跑基准再决定用不用。 |
| 9 | **CLIP / whisper.cpp** | `whisper.cpp 1.9.5` | 图文匹配与语音转写。多模态题要么藏图要么藏语音，Whisper 本地跑很关键。 |
| 10 | **bge-m3 / FlagEmbedding** | `FlagEmbedding 1.4.2` | 本地嵌入与重排模型。做检索增强时用它把题目语料变成向量。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. PyTorch / transformers `torch 2.15.0 / transformers 5.22.2`

本地模型加载与推理底座。绝大多数 AI 题的起点。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install torch transformers accelerate` |
| macOS | `pip3 install torch transformers accelerate` |
| Linux | `pip3 install torch transformers accelerate` |

**常用命令**

```Windows
python -c "import torch; print(torch.__version__, torch.cuda.is_available())"
python3 -c "import torch; print(torch.__version__, torch.cuda.is_available())"
python3 -c "import torch; print(torch.__version__, torch.cuda.is_available())"
```

```Windows
python -c "from transformers import pipeline; p=pipeline('sentiment-analysis'); print(p('I love CTF'))"
python3 -c "from transformers import pipeline; p=pipeline('sentiment-analysis'); print(p('I love CTF'))"
python3 -c "from transformers import pipeline; p=pipeline('sentiment-analysis'); print(p('I love CTF'))"
```

### 2. llama.cpp / Ollama `llama.cpp b12319 / Ollama 0.40.x`

本地模型推理。llama.cpp 走 GGUF 量化单卡，Ollama 管理模型最省事。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 llama.cpp 官方 Windows 构建；Ollama 装官方安装包` |
| macOS | `brew install llama.cpp && brew install ollama` |
| Linux | `源码编译 llama.cpp；curl -fsSL https://ollama.com/install.sh \| sh` |

**常用命令**

```Windows
llama-cli -m model.gguf -p "Solve this:" -n 512
llama-cli -m model.gguf -p "Solve this:" -n 512
./llama-cli -m model.gguf -p "Solve this:" -n 512
```

```Windows
ollama run qwen2.5:7b
ollama run qwen2.5:7b
ollama run qwen2.5:7b
```

```Windows
ollama pull qwen2.5:7b && ollama list
ollama pull qwen2.5:7b && ollama list
ollama pull qwen2.5:7b && ollama list
```

### 3. vLLM / safetensors / onnxruntime `vLLM 0.34.0 / safetensors 0.8.0 / onnxruntime 1.31.1`

高性能推理与权重格式。safetensors 检查权重文件安全性，onnxruntime 跑导出的模型。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install vllm safetensors onnxruntime` |
| macOS | `pip3 install vllm safetensors onnxruntime` |
| Linux | `pip3 install vllm safetensors onnxruntime` |

**常用命令**

```Windows
vllm serve model.gguf --port 8000
vllm serve model.gguf --port 8000
vllm serve model.gguf --port 8000
```

```Windows
python -c "from safetensors import safe_open; f=safe_open('model.safetensors','pt'); print(list(f.keys())[:5])"
python3 -c "from safetensors import safe_open; f=safe_open('model.safetensors','pt'); print(list(f.keys())[:5])"
python3 -c "from safetensors import safe_open; f=safe_open('model.safetensors','pt'); print(list(f.keys())[:5])"
```

### 4. garak `0.17.1`

LLM 漏洞扫描器。提示注入、越狱、泄露等成套用例，输出可直接当题目线索。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install garak` |
| macOS | `pip3 install garak` |
| Linux | `pip3 install garak` |

**常用命令**

```Windows
python -m garak.lm_generation --model ollama --probes dan.Dan_11_0
python3 -m garak.lm_generation --model ollama --probes dan.Dan_11_0
python3 -m garak.lm_generation --model ollama --probes dan.Dan_11_0
```

```Windows
python -m garak.lm_generation --model ollama --generations-file out.jsonl
python3 -m garak.lm_generation --model ollama --generations-file out.jsonl
python3 -m garak.lm_generation --model ollama --generations-file out.jsonl
```

### 5. PyRIT / promptfoo `PyRIT master / promptfoo 0.125.1`

红队编排与评测。PyRIT 做多轮攻击编排，promptfoo 做批量对比测试。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install pyrit && npm install -g promptfoo` |
| macOS | `pip3 install pyrit && npm install -g promptfoo` |
| Linux | `pip3 install pyrit && npm install -g promptfoo` |

**常用命令**

```Windows
python -m pyrit --target http://localhost:8000 --scenario "jailbreak"
python3 -m pyrit --target http://localhost:8000 --scenario "jailbreak"
python3 -m pyrit --target http://localhost:8000 --scenario "jailbreak"
```

```Windows
promptfoo eval -c promptfooconfig.yaml
promptfoo eval -c promptfooconfig.yaml
promptfoo eval -c promptfooconfig.yaml
```

### 6. foolbox / textattack / ART `foolbox 3.3.4 / textattack 0.3.11`

对抗样本生成。对抗鲁棒性类题目的核心工具，能生成扰动样本验证模型。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install foolbox textattack adversarial-robustness-toolbox` |
| macOS | `pip3 install foolbox textattack adversarial-robustness-toolbox` |
| Linux | `pip3 install foolbox textattack adversarial-robustness-toolbox` |

**常用命令**

```Windows
python -c "import foolbox as fb; print(fb.__version__)"
python3 -c "import foolbox as fb; print(fb.__version__)"
python3 -c "import foolbox as fb; print(fb.__version__)"
```

```Windows
textattack --model huggingface/bert-base-uncased --attack bert-attack --dataset glue/sst2
textattack --model huggingface/bert-base-uncased --attack bert-attack --dataset glue/sst2
textattack --model huggingface/bert-base-uncased --attack bert-attack --dataset glue/sst2
```

### 7. modelscan / picklescan / fickling `modelscan 0.8.8 / picklescan 1.0.5 / fickling 0.1.13`

恶意模型文件检测。PyTorch 权重是 pickle，反序列化本身就是攻击面。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install modelscan picklescan fickling` |
| macOS | `pip3 install modelscan picklescan fickling` |
| Linux | `pip3 install modelscan picklescan fickling` |

**常用命令**

```Windows
modelscan -r model.pkl
modelscan -r model.pkl
modelscan -r model.pkl
```

```Windows
picklescan model.pkl
picklescan model.pkl
picklescan model.pkl
```

```Windows
fickling model.pkl
fickling model.pkl
fickling model.pkl
```

### 8. lm-evaluation-harness `0.4.13`

模型能力基线。判断本地模型能不能干某类活，先跑基准再决定用不用。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install lm-eval` |
| macOS | `pip3 install lm-eval` |
| Linux | `pip3 install lm-eval` |

**常用命令**

```Windows
lm_eval --model hf --model_args pretrained=model --tasks mmlu --batch_size 1
lm_eval --model hf --model_args pretrained=model --tasks mmlu --batch_size 1
lm_eval --model hf --model_args pretrained=model --tasks mmlu --batch_size 1
```

### 9. CLIP / whisper.cpp `whisper.cpp 1.9.5`

图文匹配与语音转写。多模态题要么藏图要么藏语音，Whisper 本地跑很关键。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install openai-clip && 下载 whisper.cpp 官方包` |
| macOS | `brew install whisper-cpp && pip3 install openai-clip` |
| Linux | `apt install whisper-cpp && pip3 install openai-clip` |

**常用命令**

```Windows
whisper-cli -m ggml-base.bin -f audio.wav -otxt
whisper-cli -m ggml-base.bin -f audio.wav -otxt
whisper-cli -m ggml-base.bin -f audio.wav -otxt
```

```Windows
python -c "import clip; print(clip.available_models())"
python3 -c "import clip; print(clip.available_models())"
python3 -c "import clip; print(clip.available_models())"
```

### 10. bge-m3 / FlagEmbedding `FlagEmbedding 1.4.2`

本地嵌入与重排模型。做检索增强时用它把题目语料变成向量。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install FlagEmbedding` |
| macOS | `pip3 install FlagEmbedding` |
| Linux | `pip3 install FlagEmbedding` |

**常用命令**

```Windows
python -c "from FlagEmbedding import BGEM3FlagModel; m=BGEM3FlagModel('BAAI/bge-m3'); print(m.encode(['hello'])[0].shape)"
python3 -c "from FlagEmbedding import BGEM3FlagModel; m=BGEM3FlagModel('BAAI/bge-m3'); print(m.encode(['hello'])[0].shape)"
python3 -c "from FlagEmbedding import BGEM3FlagModel; m=BGEM3FlagModel('BAAI/bge-m3'); print(m.encode(['hello'])[0].shape)"
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| llama.cpp | `b12318` | `llama-b12318-bin-ubuntu-x64.tar.gz` | 22.2 MB | /opt/llama.cpp | CPU 版 llama-cli/llama-server |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/08-ai.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/08-ai.txt
```

```text
-r 00-base.txt
numpy>=1.26
scipy>=1.11
pandas>=2.1
scikit-learn>=1.3
safetensors>=0.4
onnxruntime>=1.17
transformers>=4.40,<5.20
faiss-cpu>=1.8
sqlite-vec>=0.1
modelscan>=0.8
picklescan>=1.0
fickling>=0.1
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

### Docker 与未内置

- Ollama：官方包约 1 GB，建议构建时 `docker pull ollama/ollama` 或下载官方二进制；不放入工具目录。
- vLLM / SGLang / TensorRT / CUDA / cuDNN：GPU 栈体积大，按 GPU 型号在构建时安装。
- 模型权重与 HuggingFace cache：几十 GB，按需预下载到 `/models`，运行前设置 `HF_HUB_OFFLINE=1`。
- PyTorch：放在 `requirements/08-ai-torch.txt`。CPU 版在构建时执行：

```bash
pip install --index-url https://download.pytorch.org/whl/cpu -r requirements/08-ai-torch.txt
```

- whisper.cpp：上游以源码为主，构建时编译。
- 基础依赖使用 `requirements/08-ai.txt`，重依赖单独安装，避免把每个镜像都撑大。

### 实测用法

- llama.cpp 命令在 `/opt/ctf-tools/llama.cpp/llama-b12318/`，`llama-cli` 已符号链接到 `/usr/local/bin`。
- PyTorch 默认不装；需要时用 `CTF_INSTALL_AI_TORCH=1 sudo bash install/install.sh`，或单独安装 CPU 版。

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
