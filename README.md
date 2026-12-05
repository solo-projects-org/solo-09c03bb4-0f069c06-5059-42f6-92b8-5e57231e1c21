# 理货拆码入仓（运费结算数仓）

旧理货单只有单号、连写的货种简码和实点票数。本应用把原单录入，按票数把连写简码拆成
按票序排列的货种明细；只有**切法唯一**的单据才允许确认入仓。

## 规则

- 简码长度 1～6 位，每个简码只对应一种货；码表整份维护（`简码,货名` 每行一条）。
- 按实点票数拆码：
  - 拆不出：提示并拒绝；
  - 有多种切法：列出前两种切法，拒绝入仓；
  - 切法唯一：生成预览，可确认入仓。
- 同一单号只能入仓一次（数据库唯一约束 + 确认时再查一次）。
- 已入仓单据保存入仓当时的货种快照（票序、简码、货名），换表不改动已有明细。
- 换表：新码表会对任何已入仓单据造成「拆不出 / 多解 / 唯一拆法改变票序 / 货名改动」
  时，整份拒绝，页面列出冲突单号与原因；旧码表和明细照常使用。
- 换表成功后码表版本号变化，所有旧预览作废（数据库里直接删除），必须重新预览核对
  才能确认。

## 启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据保存在命名卷 `freight-data` 的 `/app/data/freight.sqlite`，重启不丢；
`docker compose down -v` 可清空重来。

## 演示数据

首次启动（空库）自动写入演示码表和一张**已入仓**单据：

| 单号 | 连写简码 | 票数 | 唯一拆法 |
| --- | --- | --- | --- |
| TH-2026-0001 | `ABCACADE` | 4 | ABC 方钢 → AC 焊管 → A 螺纹钢 → DE 中厚板 |

录入页提示一张**未入仓**的试单，可直接点「填入试单」试拆码：

| 单号 | 连写简码 | 票数 | 唯一拆法 |
| --- | --- | --- | --- |
| TH-2026-0002 | `ABEBCACD` | 4 | AB 带钢 → E H型钢 → BCA 扁钢 → CD 镀锌板 |

试多解：`AABCD` 3 票（切法一 A AB CD，切法二 A ABC D）。
试改动冲突：在码表页把 `DE` 行删掉后提交，会列出冲突单号 TH-2026-0001 并拒绝换表。

## 不用 Docker 本地跑

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/gunicorn --workers 1 --threads 4 --bind 0.0.0.0:8000 wsgi:app
# 或开发模式：.venv/bin/flask --app wsgi run
```

## 测试

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

`tests/test_logic.py` 覆盖码表解析与拆码算法；`tests/test_app.py` 覆盖录入/预览/入仓/
重复单号/换表冲突与旧预览失效等完整流程。

## 结构

- `freight/logic.py`：纯函数，码表解析与拆码（含多解上限）。
- `freight/db.py`：SQLite 表结构与读写（码表、单据、明细、预览）。
- `freight/app.py`：Flask 路由与换表冲突检查。
- `freight/templates/`、`freight/static/`：页面与样式。

## 已知限制

- 拆码返回上限两种切法，只用于「列两种 / 判断是否唯一」，不枚举全部切法。
- 单 Worker 运行以串行化 SQLite 写入；多实例横向扩展需换数据库。
- 单据无删除/导出与用户权限；换表冲突采用「整份拒绝」，不做选择性迁移。
- 本环境没有 Docker，`docker compose up` 未实测；Dockerfile / Compose 按标准 Python 3.11 + gunicorn 编写，本地以同一启动命令（gunicorn，单 worker 多线程）验证过页面与健康检查。
