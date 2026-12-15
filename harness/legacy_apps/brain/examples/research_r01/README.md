# 跨学科研究 R01 实验包

先读 report.html 或 report.md。所有数字来自离线构造与解析计算，不是实际大模型表现。

## 运行

Python 3.10+；运行实验和测试不需要第三方包、API Key 或网络。

```bash
python research_lab.py --out results_reproduced.json
python -m unittest -v test_research_lab.py
```

## 文件

- report.html / report.md：本轮研究报告。
- references.json：18项一手来源、阅读深度和边界。
- research_lab.py：三个实验的可执行代码。
- test_research_lab.py / test_results.txt：17项测试与实际结果。
- results.json：数字、假设、反例与代码哈希。
- research_state.json：固定约束、续接依据、已完成与未解决事项。
- artifact_manifest.json：文件校验值，不包含其自身。

报告生成器 build_report.py 另外依赖 markdown-it-py；它不属于实验复现所需依赖。

## 保证边界

没有调用真实LLM，没有对外部系统进行写入，没有修改权重。有限穷举只覆盖定义的7事件模型。
原子提交仅是模拟器中的假设，不是生产级实现；完整依赖由构造给定，不是自动提取。
