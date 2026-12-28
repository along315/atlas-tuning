import { Component, lazy, Suspense, useEffect, useState, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { AlertCircle, LoaderCircle, X } from "lucide-react";
import { api, ApiError, beginSession, logout, watchSession, type SessionNotice, type User } from "./api";
import { PRODUCT_TITLE } from "./config";
import Login from "./Login";
import "./atlas.css";
import "./auth.css";

/**
 * 用户通过身份验证后才加载产品页面，避免匿名访问时加载各产品的大型依赖。
 * @returns 产品模块的动态导入 Promise，无参数。
 * @throws 产品静态资源失效时由页面错误边界提供刷新入口。
 */
async function loadProduct() {
  return import("./Product");
}

const Product = lazy(loadProduct);

type Session =
  | { state: "checking" }
  | { state: "unavailable"; message: string }
  | { state: "guest"; expired: boolean }
  | { state: "ready"; user: User };

/**
 * 展示无障碍的过渡状态，避免身份探测期间短暂泄露业务页面。
 * @param props 对象中的 message 是当前加载步骤的中文说明。
 * @returns 加载状态元素。
 * @throws 无。
 */
function Loading({ message }: { message: string }) {
  return <main className="atlas-check" role="status">
    <LoaderCircle className="atlas-spin" aria-hidden="true" />{message}
  </main>;
}

/**
 * 刷新入口文档以获取最新的静态资源版本。
 * @returns 无参数和返回值。
 * @throws 浏览器禁止文档导航时可能抛出 DOMException。
 */
function refreshPage(): void {
  window.location.reload();
}

/** 隔离产品分包及渲染失败，仍保留刷新与服务端登出能力。 */
class ProductBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  /**
   * 只记录故障状态，页面不展示内部异常或业务数据。
   * @param _error React 捕获的未知异常。
   * @returns 表示渲染失败的状态对象。
   * @throws 无。
   */
  static getDerivedStateFromError(_error: unknown): { failed: boolean } {
    return { failed: true };
  }

  /**
   * 在产品加载异常时显示恢复操作。
   * @returns 无参数，返回子页面或错误提示元素。
   * @throws 无。
   */
  render() {
    if (!this.state.failed) return this.props.children;
    return <main className="atlas-check" role="alert">
      <AlertCircle aria-hidden="true" />
      工作台暂时无法显示，请刷新后重试。
      <div className="actions">
        <button className="primary" onClick={refreshPage}>刷新页面</button>
        <button onClick={logout}>退出登录</button>
      </div>
    </main>;
  }
}

/**
 * 管理身份恢复、会话过期、跨页账号切换以及登录和业务页之间的切换。
 * @returns 无参数，返回当前身份状态对应的 React 元素。
 * @throws 无，身份接口错误转为可恢复状态。
 */
function App() {
  const [session, setSession] = useState<Session>({ state: "checking" });
  const [notice, setNotice] = useState("");

  /**
   * 切换到经过后端验证的新身份并清除旧用户的提示。
   * @param user 来自登录或会话查询的 User 对象。
   * @returns 无。
   * @throws 无。
   */
  function enter(user: User): void {
    beginSession();
    setNotice("");
    setSession({ state: "ready", user });
  }

  /**
   * 响应业务接口的 401 及用户主动退出，网络错误时不假装凭证已被撤销。
   * @param event 会话通知 SessionNotice。
   * @returns 无。
   * @throws 无。
   */
  function onSession(event: SessionNotice): void {
    if (event === "logout-error") {
      setNotice("退出未完成，请检查网络后再次退出。");
      return;
    }
    setNotice("");
    setSession({ state: "guest", expired: event === "expired" });
  }

  /**
   * 在根组件存活期间接收会话事件。
   * @returns 无参数，返回取消订阅函数。
   * @throws 无。
   */
  function subscribe() {
    return watchSession(onSession);
  }
  useEffect(subscribe, []);

  /**
   * 初次进入、回到标签页和使用工作台期间复核身份，避免过期页面长期保持打开。
   * @returns 无参数，活动会话返回取消定时器和请求的清理函数，未登录时返回 undefined。
   * @throws 无，网络错误保留重试入口。
   */
  function verifySession() {
    if (session.state !== "checking" && session.state !== "ready") return;
    const current = session.state === "ready" ? session.user : undefined;
    const controller = new AbortController();
    let checking = false;

    /**
     * 串行检查当前标签页的凭证，网络短暂中断不等同于账号失效。
     * @returns 无参数，返回检查完成的 Promise<void>。
     * @throws 无，取消检查时不改写界面状态。
     */
    async function verify(): Promise<void> {
      if (checking || (current && document.visibilityState === "hidden")) return;
      checking = true;
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      try {
        const user = await api<User>("/api/auth/me", { signal });
        if (controller.signal.aborted) return;
        if (!current || current.user_id !== user.user_id || current.shop_id !== user.shop_id ||
            current.role !== user.role || current.name !== user.name) enter(user);
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) {
          onSession(current ? "expired" : "signed-out");
        } else if (!current) {
          const message = error instanceof ApiError ? error.message : "连接超时，请检查网络后重试。";
          setSession({ state: "unavailable", message });
        }
      } finally {
        checking = false;
      }
    }

    // 登录响应已带身份，无需立刻再查一次；仅冷启动时阻塞首屏。
    if (!current) void verify();
    const timer = current ? window.setInterval(verify, 60_000) : undefined;
    if (current) document.addEventListener("visibilitychange", verify);

    /**
     * 切换账号时取消旧探测，避免旧请求覆盖刚建立的新身份。
     * @returns 无参数和返回值。
     * @throws 无。
     */
    return function stop(): void {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", verify);
    };
  }
  useEffect(verifySession, [session]);

  /** 重新发起启动探测，无参数、返回值及异常。 */
  function retry(): void {
    setSession({ state: "checking" });
  }

  /** 关闭退出失败的通知，无参数、返回值及异常。 */
  function dismiss(): void {
    setNotice("");
  }

  if (session.state === "checking") return <Loading message="正在确认登录状态…" />;
  if (session.state === "unavailable") return <main className="atlas-check" role="alert">
    <AlertCircle aria-hidden="true" />{session.message}
    <button type="button" className="primary" onClick={retry}>重新连接</button>
  </main>;
  if (session.state === "guest") return <Login expired={session.expired} onSuccess={enter} />;
  const { user } = session;
  // 将身份绑定到实例，切换门店或权限时卸载旧页面并销毁其局部缓存。
  return <>
    <ProductBoundary key={JSON.stringify([user.user_id, user.shop_id, user.role])}>
      <Suspense fallback={<Loading message="正在进入工作台…" />}>
        <Product user={user} />
      </Suspense>
    </ProductBoundary>
    {notice && <div className="atlas-session-error" role="alert">
      {notice}<button aria-label="关闭提示" onClick={dismiss}><X size={16} aria-hidden="true" /></button>
    </div>}
  </>;
}

document.title = `${PRODUCT_TITLE} · Atlas`;
createRoot(document.getElementById("root")!).render(<App />);
