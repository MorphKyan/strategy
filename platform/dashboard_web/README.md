# Platform 策略看板

看板包含概览、组合总览、组合详情、市场数据、回测分析、回测对比和策略配置。Vue 负责展示和交互，FastAPI 复用现有 Python 数据读取与统计逻辑。图表按需加载 Plotly。界面标准见 [DESIGN.md](DESIGN.md)。

## 本地运行

使用项目 Python、Node.js 24 和 pnpm 11。在仓库根目录安装依赖并启动。

~~~powershell
.\env\Scripts\python.exe -m pip install -r requirements.txt
pnpm -C platform/dashboard_web install --frozen-lockfile
pnpm -C platform/dashboard_web build
.\env\Scripts\python.exe platform\scripts\run_dashboard.py
~~~

打开 [本地看板](http://127.0.0.1:8501/)。可通过环境变量 PORT 修改端口。点击「刷新数据」重新读取本地文件。

前端开发时，在一个终端用 Uvicorn 打开 API，在另一个终端启动 Vite。

~~~powershell
.\env\Scripts\python.exe -m uvicorn src.platform_dashboard.api:app --app-dir platform --host 127.0.0.1 --port 8765
pnpm -C platform/dashboard_web dev
~~~

现有 Docker Compose 配置在构建阶段打包前端，运行时由 Uvicorn 在 8501 提供 API 和静态文件。数据和结果使用现有只读挂载。

## 个人投资入口与写入边界

首页区分策略组合与**一个独立的人民币外部账户**。策略仍由原有实盘流程管理，看板只读。账户间不合并估值，不支持跨账划拨，不接券商。外部账户按日期顺序记录现金转入、转出、期初持仓、买入和卖出；先转入期初现金，再对每个代码登记期初数量。期初持仓不是买入，不包含成本。证券代码在本账内须唯一；成交额逐笔四舍五入到分，费用单列。首版不支持删除、更正、倒序补账或计算收益。

默认部署不配置个人数据库，不创建文件，也不允许写入。需要时只给 dashboard **单独**挂载私有持久目录，例如 `/var/lib/tm-investment`；原有 `data` 和 `results` 保持只读。不要把 SQLite 放在网络共享盘，不使用真实策略文件作为台账。由管理员设置以下 dashboard 专用环境变量（不要提交真实凭据）：

- `TM_INVESTMENT_DB`：专用 SQLite 文件的绝对路径；父目录须先创建并限制权限。只读查看时可以把目录只读挂载。
- `TM_INVESTMENT_TOKEN`：随机高熵 ASCII 凭据，至少 32 字符；个人账的读取与写入都要求 Bearer。该凭据不保护旧策略看板，已有访问限制仍须保留。
- `TM_INVESTMENT_WRITE=1` 和 `TM_INVESTMENT_ORIGIN`（浏览器访问页面的精确源，例如 `https://invest.example.com`，不含路径或尾斜杠）一起开启写入。除本机回环开发外，须通过 HTTPS，且限制访问范围。请勿记录 Authorization 或请求体。

写入采用单 dashboard worker：预览不落盘；只有确认时在 SQLite 单事务中重新校验余额和流水版本、追加事件。重复确认同一个有效凭据只返回已有流水号；请求结果不明时先刷新流水，不要再创建同笔新预览。预览有效期十分钟，进程重启后需重新预览。写入备份使用 SQLite 在线备份接口或停机后的完整备份。
