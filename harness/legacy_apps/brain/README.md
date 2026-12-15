# 组件说明

此目录是 Oi-CTF-Harness 完整产品的工作台组件源码。部署请回到上一级，使用根目录 `compose.yaml` 与 `deployment/release.py`；完整部署步骤见根目录 README。

主要功能包括项目与来源管理、引用与版本检查、工具审批、候选比较、模型接入、有限预算和无人值守托管。`aovs/static/` 包含主工作台、研究台和托管页面；`examples/` 包含离线演示及明确标注的历史研究材料；`tests/` 是组件回归测试。

单独进行开发测试：

```bash
python -m unittest discover -s tests -v
python app.py demo --data /tmp/binshao-demo
```

真实运行中，生成代码和用户批准的测试都通过内部网关在独立容器中执行。通用 Python 容器无网络、仅挂载只读工作区快照。无 Docker 时拒绝执行，不降级到服务宿主。

外部写入超时或进程中断导致操作结果未知时，任务进入 `needs_reconciliation`，不会自动重放。持有本地访问令牌的用户可以在任务详情核对原始参数、填写外部记录和结论；服务端会将核对结论与检查点原子保存，并把同批剩余调用标记为未执行。核对记录是人工判断，不是可信平台回执，也不会直接把研究任务判为成功。任务转为暂停后，必须由用户显式继续；若账本和检查点无法匹配，任务保持停止。

继承的组件许可证位于 LICENSE。第三方资源许可证由其各自作者持有，见上级 harness/docs/DEPENDENCIES.md。
