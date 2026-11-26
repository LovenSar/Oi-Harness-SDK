"""仓库根目录的本地入口。

  python main.py
      启动浏览器对话，自动打开页面，工作目录沿用最近一次对话的目录。

  python main.py ctf
      用 CTF core 直接解题。工作目录默认是仓库下的 work/，
      其中需要有 task.json。知识库、256K 上下文和最高推理档会自动补上。
      .env 里已经写过的值保持不变。

  python main.py chat
      启动本地对话。

  python main.py run --prompt-file task.txt
      把 UTF-8 文本文件作为一次任务输入，运行后退出。

  python main.py task.txt
      上一条命令的文件路径简写。

  python main.py solve --work _temp/harness_demo --demo
      用本地假平台跑一道演示题。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from runtime_support import parse_env_file


ROOT = Path(__file__).resolve().parent
CTF_CONTEXT_WINDOW_TOKENS = "auto"
CTF_REASONING_EFFORT = "max"


def _prepare_path() -> None:
    tools = str(ROOT / "tools")
    root = str(ROOT)
    if tools not in sys.path:
        sys.path.insert(0, tools)
    if root not in sys.path:
        sys.path.insert(0, root)


def load_env_file(path: Path, env: dict[str, str]) -> None:
    """把仓库 .env 填进 env。已经存在的键保持不变。"""
    for key, value in parse_env_file(path).items():
        env.setdefault(key, value)


def apply_ctf_defaults(env: dict[str, str], root: Path, env_file: Path) -> Path:
    """补齐 CTF 最快强档配置，并返回本次挂载的工作目录。"""
    load_env_file(env_file, env)
    env.setdefault("CHAMPION_RUNTIME", "core")
    env.setdefault("CHAMPION_CONTEXT_WINDOW_TOKENS", CTF_CONTEXT_WINDOW_TOKENS)
    env.setdefault("LLM_REASONING_EFFORT", CTF_REASONING_EFFORT)
    env.setdefault("CTFY_KB_DIR", "knowledge")
    env.setdefault("CTFY_KB_ROOT", "knowledge_local")
    env.setdefault("CTFY_KB_INDEX", "knowledge_local/index/knowledge.sqlite")
    env.setdefault("CTFY_WORK_DIR", str(root / "work"))
    for key in ("CTFY_WORK_DIR", "CTFY_KB_DIR", "CTFY_KB_ROOT", "CTFY_KB_INDEX"):
        value = env.get(key, "")
        if value and not Path(value).is_absolute():
            env[key] = str((root / value).resolve())
    return Path(env["CTFY_WORK_DIR"])


def _start_ctf() -> int:
    work = apply_ctf_defaults(os.environ, ROOT, ROOT / ".env")
    work.mkdir(parents=True, exist_ok=True)
    task_path = work / "task.json"
    if not task_path.is_file():
        print(f"CTF 工作目录还没有题目: {task_path}", file=sys.stderr)
        print("把 task.json 和附件放到该目录，或先设置 CTFY_WORK_DIR。", file=sys.stderr)
        return 2
    print(
        "CTF core"
        f"  work={work}"
        f"  model={os.environ.get('LLM_MODEL') or os.environ.get('OPENAI_MODEL') or 'unset'}"
        f"  reasoning={os.environ.get('LLM_REASONING_EFFORT')}"
        f"  context={os.environ.get('CHAMPION_CONTEXT_WINDOW_TOKENS')}"
        f"  output={os.environ.get('LLM_MAX_TOKENS', '65536')}",
        flush=True,
    )
    import champion_agent
    return champion_agent.main()


def _start_chat(args: list[str]) -> int:
    sys.argv = ["main.py", *args]
    from local_chat_cli import main as chat_main
    return chat_main()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    _prepare_path()
    if not args:
        args = ["chat", "--web"]
    if args[0] == "solve":
        sys.argv = ["main.py", *args[1:]]
        from local_harness import main as solve_main
        return solve_main()
    if args[0] == "chat":
        return _start_chat(args[1:])
    if args[0] == "run":
        run_args = args[1:]
        if run_args and not run_args[0].startswith("-"):
            run_args = ["--prompt-file", *run_args]
        elif not any(arg == "--prompt-file" or arg.startswith("--prompt-file=")
                     for arg in run_args):
            print("run 需要一个 Prompt 文件：python main.py run --prompt-file task.txt",
                  file=sys.stderr)
            return 2
        return _start_chat(run_args)
    if args[0].startswith("-") and any(
            arg == "--prompt-file" or arg.startswith("--prompt-file=")
            for arg in args):
        return _start_chat(args)
    if args[0] == "ctf":
        if len(args) > 1:
            print("python main.py ctf 不接受额外参数；工作目录由 CTFY_WORK_DIR 决定。",
                  file=sys.stderr)
            return 2
        return _start_ctf()
    if not args[0].startswith("-") and Path(args[0]).expanduser().is_file():
        return _start_chat(["--prompt-file", *args])
    print("对话用 python main.py；CTF core 用 python main.py ctf。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
