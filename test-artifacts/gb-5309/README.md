# gb-5309 测试工件

真实 PostgreSQL 上的端到端验证，不使用模拟数据库。

## 环境准备

测试需要一个可创建 schema 的 PostgreSQL 15/16 库，以及装好 `backend/requirements.txt` 的 Python 环境。

```sh
export GB5309_DATABASE_URL='postgresql+psycopg://app@/postgres?host=/tmp/pgrun&port=55432'
```

未设置环境变量时数据库用例自动跳过，输入校验与补记折叠的纯函数用例仍会执行。

## 运行

在仓库根目录执行：

```sh
PYTHONPATH=backend python -m unittest discover -s test-artifacts/gb-5309/tests -v
```

## 覆盖的验收口径

| 测试范围 | 覆盖要求 |
| --- | --- |
| 样本断言 | `SPEC.expect` 固定指标；重复演练同一输入生成相同业务证据 |
| 报到号与号外补记 | 报到号及以前照收但不重复加时，号外已收补记加到同一版底数 |
| 乱序补传与重试 | 补记可乱序、分批到达；同一补记重试只记一次，异值报同号冲突 |
| 缺号待核 | 报到号以外缺号时后续补记照收并报待核；补齐或被更高版次整单改时覆盖后按原精度验收 |
| 并发一致性 | 验收在同一可重复读快照上取底数与补记，快照外的新补记不入本次结果 |
| 验收接口 | 返回门禁、阻断项和待核工单；格式错误返回 422；独立 schema 每次清理 |
