"""单仓浏览器验收。只访问显式确认的本机合成环境，保留独立的诊断与录制结果。"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image
from playwright.sync_api import BrowserContext, ConsoleMessage, Page, Request, Response, Route, sync_playwright

if __package__:
    from .case import run
else:
    from case import run

HERE = Path(__file__).resolve().parent
PRODUCT = "atlas-tuning"
DEFAULT_PORT = 8621
SIZE = {"width": 1440, "height": 940}
REQUIRED = ("overview", "result")
CLEAN_STYLE = "[data-atlas-capture] {visibility: hidden !important;}"
CURSOR_SCRIPT = r"""
/** 在主文档显示短时空心指针。无参数，无返回值，无预期异常。 */
function prepareAtlasCursor() {
  if (window !== window.top) return;
  let ring, fade;
  /** 根据指针事件移动轮廓。event 为 PointerEvent，无返回值，文档卸载时直接跳过。 */
  function show(event) {
    if (!document.body) return;
    if (!ring || !ring.isConnected) {
      ring = document.createElement("span");
      ring.setAttribute("aria-hidden","true");
      ring.setAttribute("data-atlas-capture","cursor");
      ring.style.cssText = "position:fixed;inset:0 auto auto 0;pointer-events:none;width:20px;height:20px;"+
        "border-radius:50%;border:2px solid #007e71;box-shadow:0 0 0 2px #fff,0 1px 6px #12373460;"+
        "z-index:2147483647;opacity:0;transition:opacity .12s,transform .16s ease-out;box-sizing:border-box";
      document.body.append(ring);
    }
    ring.style.transform = "translate("+ (event.clientX-10) +"px,"+ (event.clientY-10) +"px)";
    ring.style.opacity = "1";
    clearTimeout(fade);
    fade = setTimeout(conceal, 560);
    if (event.type === "pointerdown") {
      // 只动画边缘，不在应用的文字或数据上叠加说明文字。
      ring.animate([{outline:"2px solid #007e71cc",outlineOffset:"0px"},
                    {outline:"2px solid #007e7100",outlineOffset:"14px"}],{duration:470});
    }
  }
  /** 移开鼠标后隐去轮廓，无参数和返回值，无预期异常。 */
  function conceal() { if (ring) ring.style.opacity = "0"; }
  /** 仅采集控件类型和短标签。event 为 Event，无返回值，不读取表单值。 */
  function trace(event) {
    const item = event.target.closest?.("button,a,select,input,textarea,[role=button],[role=tab],summary,label");
    if (!item || item.type === "password") return;
    let name = item.getAttribute("aria-label") || item.getAttribute("placeholder") ||
               item.getAttribute("title") || "";
    if (!name && item.matches("button,a,summary,[role=button],[role=tab]")) name = item.innerText || "";
    window.atlasRecordAction(event.type, item.tagName.toLowerCase(), name.replace(/\s+/g," ").trim().slice(0,65));
  }
  document.addEventListener("pointermove",show,true);
  document.addEventListener("pointerdown",show,true);
  document.addEventListener("click",trace,true);
  document.addEventListener("change",trace,true);
}
prepareAtlasCursor();
"""


def redact(message: object, secret: str) -> str:
    """将任意消息及字符串口令转换成脱敏字符串，无预期异常。"""
    text = str(message).replace(secret, "[已隐藏]") if secret else str(message)
    text = re.sub(r"(?i)\b(password|secret|token|cookie|authorization|api[_-]?key)\b[\s:=]+\S+", r"\1=[已隐藏]", text)
    text = re.sub(r"(https?://[^\s?#]+)[?#][^\s]+", r"\1", text)
    return re.sub(r"[a-zA-Z0-9_\-]{40,}", "[长标识已隐藏]", text)


def clean_report(data: object, password: str) -> object:
    """递归处理报告对象和测试口令字符串，返回结构不变的脱敏副本，不含循环引用时无预期异常。"""
    # 脱敏只处理字段值，直接在已序列化的 JSON 上替换会破坏引号转义。
    if isinstance(data, dict):
        return {key: clean_report(value, password) for key, value in data.items()}
    if isinstance(data, list):
        return [clean_report(value, password) for value in data]
    if isinstance(data, str):
        return redact(data, password)
    return data



def login(context: BrowserContext, username: str, password: str) -> None:
    """以 BrowserContext 和显式提供的账号、口令字符串登录。无返回，服务或身份不符抛 RuntimeError，网络错误透传。"""
    # 在送出凭据之前先确认服务标识，防止指定错端口导致跨项目写入。
    health = context.request.get("/health", max_redirects=0, timeout=8000)
    if not health.ok or health.json().get("service") != PRODUCT or health.json().get("status") != "ok":
        raise RuntimeError("服务标识或健康检查不符合本仓要求，已停止")
    response = context.request.post("/api/auth/login", data={"username": username, "password": password},
                                    max_redirects=0, timeout=15000)
    if not response.ok:
        raise RuntimeError(f"合成验收账号登录失败，HTTP {response.status}")
    # 不在浏览器中输入口令，在开始截屏前确认会话实际绑定的店铺与角色。
    identity = context.request.get("/api/auth/me", max_redirects=0, timeout=10000)
    if not identity.ok:
        raise RuntimeError(f"无法复核验收会话，HTTP {identity.status}")
    account = identity.json()
    if account.get("shop_id") != "shop-a" or account.get("role") != "admin":
        raise RuntimeError("验收需要合成 A 店的管理员身份，已停止")


def screenshot(page: Page, path: Path) -> None:
    """将 Page 当前视口以干净 PNG 写入目标 Path。无返回值，页面关闭或文件损坏时抛出浏览器错误、OSError 或 ValueError。"""
    page.screenshot(path=path, caret="hide", style=CLEAN_STYLE, scale="css", timeout=10000,
                    mask=[page.locator("input[type=password]:visible")])
    with Image.open(path) as picture:
        if picture.size != (SIZE["width"], SIZE["height"]):
            raise ValueError("截图视口未符合录制要求")
        picture.verify()


def browser_flow(username: str, password: str, folder: Path, report: dict, record: bool) -> tuple[Path | None, float]:
    """以账号和口令 str、临时目录 Path、报告 dict 与录制开关 bool 执行场景，返回可选视频路径与待裁减秒数，失败抛浏览器或断言异常。"""
    def local_only(route: Route) -> None:
        """接收浏览器 Route 并限制外部访问。无返回，页面关闭时可能抛浏览器异常。"""
        address = route.request.url
        if address.startswith((report["url"] + "/", "blob:" + report["url"] + "/", "data:")):
            route.continue_()
        else:
            route.abort("blockedbyclient")

    start = time.monotonic()
    trim = 0.0
    shots: set[str] = set()
    page = None

    def elapsed() -> float:
        """取录制开始后的秒数。无参数，返回非负浮点数，无预期异常。"""
        return round(max(0.0, time.monotonic()-start-trim), 2)

    def action(kind: str, tag: str, name: str) -> None:
        """保存事件类型、标签名和控件短描述三个字符串，无返回值，无预期异常。"""
        report["steps"].append({"time": elapsed(), "event": kind, "tag": tag, "label": redact(name, password)[:70]})

    def response_seen(response: Response) -> None:
        """接收浏览器 Response，只记录路径和响应码，无返回值，非法网址会抛出 ValueError。"""
        path = urlsplit(response.url).path
        meta = {"time": elapsed(), "method": response.request.method, "path": path, "status": response.status}
        if path.startswith("/api/"):
            report["requests"].append(meta)
        if response.status >= 400:
            report["network_errors"].append(meta)

    def request_failed(request: Request) -> None:
        """收集未取得响应的 Request 并省略查询串及请求体。无返回值，非法网址会抛出 ValueError。"""
        # 关闭预览或切换片段会主动取消媒体流，单列这些事件，不能掩盖普通接口断连。
        cancelled = request.failure == "net::ERR_ABORTED" and request.resource_type in {"media", "image"}
        key = "media_cancellations" if cancelled else "network_errors"
        report[key].append({"time": elapsed(), "method": request.method, "path": urlsplit(request.url).path,
                            "failure": request.failure or "未收到响应"})

    def console_event(message: ConsoleMessage) -> None:
        """记录 ConsoleMessage 错误及警告。无返回值，消息转换异常时向上抛出。"""
        if message.type in ("error", "warning"):
            key = "console_errors" if message.type == "error" else "console_warnings"
            report[key].append({"time":elapsed(),"text":redact(message.text,password)[:420]})

    def page_error(error: Exception) -> None:
        """收集未捕获的页面异常对象。无返回值，无预期异常。"""
        report["page_errors"].append({"time":elapsed(),"error":redact(error,password)[:500]})

    def shot(name: str) -> None:
        """写入指定字符串名称的业务截图，保留前后停顿。无返回值，名称非法或进入登录页时抛出 ValueError 或 RuntimeError。"""
        if not re.fullmatch(r"[a-z][a-z0-9_\-]{0,39}", name):
            raise ValueError("截图名称只能使用小写字母、数字、下划线及短横线")
        page.wait_for_timeout(680)
        if page.locator(".atlas-auth, .atlas-check[role=alert], input[type=password]:visible").count():
            raise RuntimeError("页面尚未进入业务功能或已失去会话")
        screenshot(page, folder/(name + ".png"))
        shots.add(name)
        report["steps"].append({"time": elapsed(), "event":"screenshot", "name":name})
        page.wait_for_timeout(920)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_BIN") or None,
                                     headless=True, slow_mo=155 if record else 0,
                                     args=["--disable-dev-shm-usage", "--no-proxy-server"])
        context = browser.new_context(base_url=report["url"], viewport=SIZE, screen=SIZE,
                                      device_scale_factor=1, locale="zh-CN", timezone_id="Asia/Shanghai",
                                      record_video_dir=folder if record else None,
                                      record_video_size=SIZE if record else None,
                                      service_workers="block", color_scheme="light")
        context.set_default_timeout(20000)
        context.route("**/*", local_only)
        authenticated = False
        try:
            login(context, username, password)
            authenticated = True
            context.expose_function("atlasRecordAction", action)
            context.add_init_script(script=CURSOR_SCRIPT)
            page = context.new_page()
            start = time.monotonic()
            page.on("response", response_seen)
            page.on("requestfailed", request_failed)
            page.on("console", console_event)
            page.on("pageerror", page_error)
            response = page.goto("/", wait_until="domcontentloaded", timeout=30000)
            if not response or response.status != 200:
                raise RuntimeError("服务未提供已构建的前端入口")
            # SSE 不会自然结束，以正确挂载的工作区和首屏字体作为可交互条件。
            page.locator("#root > :not(.atlas-check):not(.atlas-auth), .atlas-auth, .atlas-check[role=alert]").first.wait_for(state="visible")
            if page.locator(".atlas-auth, .atlas-check[role=alert]").count():
                raise RuntimeError("身份已过期或工作台加载失败")
            page.evaluate("document.fonts.ready")
            page.wait_for_timeout(480)
            trim = max(0.0, time.monotonic() - start - 0.16)
            report["steps"].append({"time": 0.0, "event":"ready"})
            page.wait_for_timeout(950)
            run(page, shot)
            for required in REQUIRED:
                if required not in shots:
                    raise RuntimeError(f"缺少正式素材 {required}.png")
            page.wait_for_timeout(900)
            if report["page_errors"] or report["network_errors"] or report["console_errors"]:
                raise RuntimeError("发现页面、控制台或网络错误，请检查报告")
            video = page.video
            if record and not video:
                raise RuntimeError("未收到浏览器录制句柄")
        except Exception:
            if page and not page.is_closed():
                try:
                    screenshot(page, folder.parent / "failure.png")
                    report["failure_screenshot"] = "failure.png"
                except Exception as error:
                    report["screenshot_error"] = redact(error, password)[:500]
            raise
        finally:
            # 使用独立 HTTP 请求销毁服务端会话，避免跳转登录页进入成片。
            if page and not page.is_closed():
                page.close()
            try:
                if authenticated or context.cookies():
                    logout = context.request.post("/api/auth/logout", max_redirects=0, timeout=4000)
                    if not logout.ok:
                        report["logout_warning"] = f"HTTP {logout.status}"
            except Exception as error:
                report["logout_warning"] = redact(error, password)[:500]
            context.close()
            browser.close()
        return video.path() if video else None, trim


def transcode(source: Path, trim: float, target: Path) -> float:
    """将源 Path 剪去浮点秒数的初始加载并输出目标 Path。返回实测时长，转码失败或规格异常时抛出 CalledProcessError 或 ValueError。"""
    subprocess.run(["ffmpeg","-loglevel","error","-nostdin","-y","-ss",f"{trim:.3f}","-i",str(source),
                    "-an","-c:v","libx264","-threads","2","-preset","veryfast","-pix_fmt","yuv420p",
                    "-crf","18","-movflags","+faststart",str(target)],check=True, timeout=300)
    raw = subprocess.check_output(["ffprobe","-v","error","-of","json","-show_entries",
                                   "stream=codec_name,width,height:format=duration",str(target)],timeout=25)
    result = json.loads(raw)
    duration = float(result["format"]["duration"])
    if duration < 2 or result["streams"] != [{"codec_name":"h264", **SIZE}]:
        raise ValueError("录制结果时长、分辨率或编码不符合约定")
    return duration



def main() -> int:
    """无参数，从命令行和环境读取合成验收配置，返回进程状态整数。无效参数触发 SystemExit，目录错误抛 OSError。"""
    parser = argparse.ArgumentParser(description=f"{PRODUCT} 本机合成浏览器回归")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="覆盖本机端口，不能指定其他主机")
    parser.add_argument("--no-video", action="store_true", help="仅执行断言、截图和报告，跳过视频录制与转码")
    args = parser.parse_args()
    # 禁止优化模式剔除 case.py 中的业务断言，从而把失败用例误报为通过。
    if not __debug__:
        parser.error("回归依赖业务断言，请关闭 Python 优化模式")
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 至 65535 之间")
    if os.environ.get("ATLAS_E2E_CONFIRM") != "SYNTHETIC_ONLY":
        parser.error("仅可对独立合成数据执行，请先设置 ATLAS_E2E_CONFIRM=SYNTHETIC_ONLY")
    # 在生成浏览器子进程前从环境移除秘密，避免它们被下游工具继承。
    username = os.environ.pop("ATLAS_E2E_USER", "").strip()
    password = os.environ.pop("ATLAS_E2E_PASSWORD", "")
    if not username or not password:
        parser.error("必须显式提供 ATLAS_E2E_USER 和 ATLAS_E2E_PASSWORD")
    if not args.no_video and not all(shutil.which(binary) for binary in ("ffmpeg", "ffprobe")):
        parser.error("录制需要 ffmpeg 和 ffprobe，可使用 --no-video 执行截图回归")
    now = datetime.now(timezone.utc)
    parent = HERE / "artifacts"
    parent.mkdir(mode=0o700, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix=now.strftime("%Y%m%dT%H%M%SZ-"), dir=parent))
    report = {"repo": PRODUCT, "url": f"http://127.0.0.1:{args.port}", "started_at": now.isoformat(),
              "ok": False, "recording": not args.no_video, "steps": [], "requests": [],
              "network_errors": [], "console_errors": [], "page_errors": [], "console_warnings": [],
              "media_cancellations": []}
    try:
        with tempfile.TemporaryDirectory(prefix=".work-", dir=destination) as temporary:
            folder = Path(temporary)
            video, trim = browser_flow(username, password, folder, report, not args.no_video)
            if "logout_warning" in report:
                raise RuntimeError("退出验收会话失败")
            if video is not None:
                report["duration_seconds"] = transcode(video, trim, destination / "walkthrough.mp4")
            for name in REQUIRED:
                (folder / f"{name}.png").replace(destination / f"{name}.png")
            report["ok"] = True
    except Exception as exc:
        report["error"] = redact(exc, password)[:1500]
        report["exception"] = type(exc).__name__
    result = destination / "report.json"
    result.write_text(json.dumps(clean_report(report, password), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("验收通过" if report["ok"] else "验收失败", result.relative_to(HERE))
    if not report["ok"]:
        print(report.get("error", "请检查诊断报告"), file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
