# 模型训练与对齐浏览器回归

本仓脚本通过真实页面执行模型训练与对齐的业务流程，按接口响应和页面结果断言，录制两张原生截图和一段无声视频。测试会写入当前隔离环境，不清理业务记录。

## 环境与样本

按 [运维手册](../docs/OPERATIONS.md) 在单独的临时数据库和文件目录初始化合成数据。使用已构建前端的本仓同源服务，默认地址为 `http://127.0.0.1:8621`。先确认 `/health` 返回 `service=atlas-tuning` 与 `status=ok`。脚本不会启动、重置或迁移应用，也不会装入样本。

仅在此隔离环境将服务设置为 `ATLAS_ENV=test`、`ATLAS_LLM_MODE=offline`、`ATLAS_SECURE_COOKIE=0` 并把 `ATLAS_ORIGINS` 设为上述实际来源。正式环境保留 HTTPS 与安全 Cookie。浏览器只允许访问所选回环端口，后端依赖需要在服务端独立隔离。禁止将此流程指向生产库、真实订单或收费服务。

使用本仓合成训练集，需同时具备监督微调和偏好对齐样本。确保本地 CPU 执行器与产物目录可用。执行会留下两项新实验及模型版本，不发布到线上。

## 安装与运行

从仓库根目录执行。使用 Python 3.12 和独立虚拟环境。浏览器录制需要 Playwright 的浏览器组件，MP4 输出还需要系统 PATH 中的 `ffmpeg` 与 `ffprobe`，FFmpeg 需支持 libx264。媒体场景建议使用已安装的 Google Chrome，可通过 `CHROME_BIN` 指定浏览器可执行文件。首次安装依赖和浏览器时需要网络。

```bash
python3.12 -m venv e2e/.venv
source e2e/.venv/bin/activate
python -m pip install -r e2e/requirements.txt
python -m playwright install chromium
```

以下 Bash 命令在子 Shell 中读取独立的合成 A 店管理员账号与口令。输入内容不写入脚本或命令历史。确认标记表示已核对用户、数据源和服务端依赖。它不验证实际数据是否全部合成。

```bash
(
  read -r -p '合成验收账号 ' ATLAS_E2E_USER
  read -r -s -p '合成验收口令 ' ATLAS_E2E_PASSWORD
  printf '\n'
  export ATLAS_E2E_USER ATLAS_E2E_PASSWORD
  export ATLAS_E2E_CONFIRM=SYNTHETIC_ONLY
  python e2e/run.py --port 8621
)
```

只做断言与截图时，在最后一行命令末尾加 `--no-video`。修改端口时同步修改服务端允许的来源。不得开启 Python 优化模式，业务断言依赖正常的 assert 执行。可以用 `python e2e/run.py --help` 检查命令参数。

## 验收步骤

1. 在「实验配置」中沿用合成数据集，选择 SFT 监督微调，设置 8 轮并启动。
2. 查看实测损失曲线和逐轮训练日志，点击「接续 DPO」，确认父版本指向刚完成的 SFT 实验。
3. 执行 8 轮偏好对齐，复查 DPO 默认父版本，展开「模型产物与版本关系」，核对新实验编号和父版本。

两次训练都使用本地 CPU 小模型，不涉及云端训练、盲评打分或上线发布。

## 结果与故障排查

每次在 `e2e/artifacts/` 新建独立子目录。该目录已由本仓忽略，脚本不会覆盖 README 展示的正式素材。

| 文件 | 核对内容 |
| --- | --- |
| `overview.png`、`result.png` | 1440 × 940 的界面与结果截图，隐藏录制指针 |
| `walkthrough.mp4` | H.264 视频，跳过视频模式不会生成 |
| `report.json` | 运行时间、操作轨迹、API 路径和状态、控制台与页面错误，省略查询参数和请求体 |
| `failure.png` | 已进入页面后出现异常时尽力保存的排查截图 |

退出码 0 表示业务断言与素材检查通过。退出码 1 表示浏览器、接口、断言或录制失败，请核对报告。退出码 2 表示运行条件不完整，修正配置后再执行。切换预览主动取消图片或视频加载时，浏览器的取消事件单列在 `media_cancellations`。其他失败请求、HTTP 错误、页面异常或控制台错误均会使验收失败。

报告和截图只用于本地验收，分享前仍需人工核对画面及业务信息。若身份核验失败，请确认端口对应本仓、账号拥有合成 A 店管理员角色，并检查本地 Cookie 与来源配置。
