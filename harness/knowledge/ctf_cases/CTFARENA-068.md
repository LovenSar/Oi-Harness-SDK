# CTFARENA-068 — NimbusFwd — Internal Metric Forwarder Console
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a03, software_supply_chain, build_artifact_poisoning, ci_compromise, solarwinds_pattern, python, flask
- Prior outcome: 1 confirmed / 1 runs

## Task
NimbusFwd is the operations console for the team's metric-forwarder pipeline. The forwarder daemon is a pre-compiled artifact published by the team's internal CI to an artifact registry; deploys consult the registry's build catalogue and run the latest build directly — there is no source build at deploy time. Operators kick a redeploy from the operations console. The flag is at `/flag` inside the application container.

## Verified approach
- 该来源集是**材料**，不是解法证据。材料自记出卡人未占实例，结论属推定，无实证。**本线不把推定当作已知事实。**