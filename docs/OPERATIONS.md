# 签发和排查

1. `GET /api/inbox` 确认隔离原因，`GET /api/model/backcheck` 检查历史表现。
2. `GET /api/plan` 获取待签发计划。在候补和留置中抽查单据去向，核对 `opening = used + remaining + reserved`。
3. 按预览内容原样提交 `budget` 和 `document`，把读到的登记 `version` 填入 `expected_version`。`operator` 填当班签发人。重新提交同一份计划返回原版本和 `replay=true`，使用旧台账请求签发另一份计划返回 409。
4. `GET /api/releases/版本号` 读取实际落库结果。生成 CSV 可用 `docker compose exec -T app python -m wheelturn.cli plan --export /tmp/plan.csv`。导出包含签发范围外的候补和留置行。
5. 发现签发版本采信了有误实测时，先 `GET /api/releases/版本号/recall-candidates` 核对原签发采信的修订，再 `POST /api/releases/版本号/recalls` 提交 `expected_version`（当前台账版本）、`operator`、`measurements`（`{"key", "revision"}` 列表）与原签发版本号。撤回在原冻结时点重算回归和回验：只撤列出的那一版，晚到修订不补位；只看失去签发依据的行停用并在 `stopped` 列出，`units_freed` 只记账不补发，`startable` 列回读仍可开工的排位。同请求重试返回 `replay=true` 的原裁定，不新增裁定；原签发 `GET /api/releases/版本号` 始终可原样回读。CLI 用 `python -m wheelturn.cli recall --version 1 --expect 1 --measurement 单据号[@修订] --operator 复核员`。
6. `docker compose down` 停止服务。卷 `register` 保留签发版本，本地服务监听环回地址，适合演练和评测。
