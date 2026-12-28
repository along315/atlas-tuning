# HTTP 接口索引

以下列表从应用路由生成。参数、请求结构和响应类型请导入 [OpenAPI 文档](openapi.json)。接口按会话授权，未登录返回 401，无操作权限时返回 403。浏览器修改请求须来自允许的来源，凭据不要放入 URL。

| 方法 | 路径 | 处理说明 |
|---|---|---|
| GET | `/health` | 无参数，检查数据库连通性后返回状态字典，数据库异常使探针失败 |
| POST | `/api/auth/login` | 校验 Login、Request 来源和 Session，给 Response 设置 Cookie，返回身份字典，失败抛 401 或 429 |
| POST | `/api/auth/logout` | 从 Request 读取令牌，在 Session 和 Response 同时撤销，返回状态字典，数据库异常回滚 |
| GET | `/api/auth/me` | 返回 Actor 身份字典，身份缺失由依赖抛 401 |
| GET | `/api/audit` | 按 Actor 店铺从 Session 分页读取审计，整数 limit 和 offset 限制范围，可选追踪串筛选；返回字典，越权或参数无效抛 HTTPException |
| GET | `/ready` | 接收 Request，仅返回包含 ready 布尔值的 JSONResponse，未就绪为 503，无预期异常 |
| GET | `/api/admin/readiness` | 按 Request 与已认证管理员 me（Actor）实时核验本店，返回字典，未登录或越权由依赖抛 HTTPException |
| GET | `/api/overview` | 按 session 会话及 me 身份读取工作台字典，数据库错误向上传递 |
| POST | `/api/datasets` | 根据 body 导入请求、session 及 me 创建快照，返回统计字典，数据异常或并发冲突抛 HTTPException |
| GET | `/api/datasets/{dataset_id}` | 按 dataset_id 字符串、session 和 me 读取样本分区字典，跨店抛 HTTPException |
| GET | `/api/datasets/{dataset_id}/recipe` | 用 dataset_id、stage 字符串及 session、me 返回当前快照配方字典，跨店抛 HTTPException |
| GET | `/api/datasets/{dataset_id}/bundle` | 用 dataset_id 字符串、session 会话和 me 身份生成 ZIP 响应，快照不可用抛 HTTPException |
| POST | `/api/runs` | 受理 body 训练参数、session 与 me，返回作业字典，父版本或幂等校验异常抛 HTTPException |
| GET | `/api/runs/{run_id}` | 用 run_id 字符串、session 和 me 查询运行字典，作业不可见抛 HTTPException |
| POST | `/api/runs/{run_id}/retry` | 用 run_id 字符串、session 和 me 恢复作业，返回运行字典，租约有效或已完成抛 HTTPException |
| POST | `/api/runs/{run_id}/cancel` | 根据 run_id 字符串、session 会话和 me 操作员取消作业，返回当前状态字典，无权限或状态冲突抛 HTTPException |
| POST | `/api/ranking` | 按 body 指定的模式、session 和 me 持久化同 K 对照并返回明细字典，推理故障抛 HTTPException |
| GET | `/api/ranking/{study_id}` | 按 study_id 字符串、session 和 me 查询实验字典，跨店抛 HTTPException |
| GET | `/api/blind` | 按 run_id 字符串、session 和 me 返回未提交的盲评题字典，作业无效抛 HTTPException |
| POST | `/api/blind/{ballot_id}/score` | 按 ballot_id 字符串、body 评分、session 和 me 提交三版评分，返回汇总字典，重复或越权抛 HTTPException |
| GET | `/api/blind/{run_id}/report` | 按 run_id 字符串、session 和 me 返回匿名分数明细与汇总字典，越权抛 HTTPException |
| GET | `/api/runs/{run_id}/admission` | 按 run_id 字符串、session 会话、me 员工和 study_id 可空实验号返回门禁字典，越权或依赖不可用抛 HTTPException |
| POST | `/api/deployments` | 按 body 切换命令、session 和 me 发布模型，返回版本字典，门禁或版本冲突抛 HTTPException |
| POST | `/api/deployments/rollback` | 按 body 修订号、session 和 me 重新校验上一版本并回退，返回版本字典，无可用目标抛 HTTPException |
| GET | `/api/deployment` | 用 session 会话和 me 身份查询当前可加载的发布字典，产物损坏抛 HTTPException |
| POST | `/api/preview` | 以问题事实、会话、消费身份和请求中的启动状态生成回复字典，越权、内容不安全或模型损坏抛 HTTPException |
| POST | `/api/compare` | 用 body 对照请求、session 和 me 返回同一事实的三版输出字典，非法输入或依赖缺失抛 HTTPException |
| POST | `/api/v1/chat/completions` | 按网关消息、会话、服务身份和请求生成 P06 已审事实的兼容回复字典，结构错误抛 HTTPException |
| POST | `/api/runs/{run_id}/evaluate` | 用 run_id 字符串、session 和 me 向 P03 登记验证案例并返回本地对照字典，服务异常或无验证集抛 HTTPException |
