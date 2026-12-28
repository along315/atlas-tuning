/** 由身份接口签发的只读用户信息，所有业务权限仍由后端逐请求核验。 */
export interface User {
  readonly user_id: string;
  readonly name: string;
  readonly role: string;
  readonly shop_id: string;
}

/** 用于区分登录失效、主动退出以及用户可重试的登出错误。 */
export type SessionNotice = "expired" | "signed-out" | "logout-error";

/** 保留 HTTP 状态码，让调用方可以区分身份过期、无权限与服务异常。 */
export class ApiError extends Error {
  /**
   * 创建可直接展示的接口异常。
   * @param status HTTP 状态码，网络不可用时为 0。
   * @param message 面向用户的错误信息字符串。
   * @returns 携带状态码的异常实例。
   * @throws 无。
   */
  constructor(readonly status: number, message: string) {
    super(message);
    this.name = "ApiError";
  }
}

let sessionRevision = 0;
let signingOut = false;
const sessionListeners = new Set<(notice: SessionNotice) => void>();

/**
 * 订阅会话变化，使业务组件可以直接调用退出按钮。
 * @param listener 接收 SessionNotice 的同步回调。
 * @returns 无参数的取消订阅函数。
 * @throws 无。
 */
export function watchSession(listener: (notice: SessionNotice) => void): () => void {
  sessionListeners.add(listener);
  /** 组件卸载时脱离通知集合；无参数、返回值和异常。 */
  return function unsubscribe(): void {
    sessionListeners.delete(listener);
  };
}

/**
 * 标记新身份已建立，让上一个用户的迟到响应无法清除新会话。
 * @returns 无返回值，无参数。
 * @throws 无。
 */
export function beginSession(): void {
  sessionRevision += 1;
}

/**
 * 发布登录状态变动，先推进会话版本以合并并发失效响应。
 * @param notice 身份事件类型 SessionNotice。
 * @returns 无。
 * @throws 订阅回调自身的异常。
 */
function notify(notice: SessionNotice): void {
  if (notice !== "logout-error") sessionRevision += 1;
  for (const listener of sessionListeners) listener(notice);
}

/**
 * 读取接口的公开报错，排除验证器中的原始输入、口令和反向代理页面。
 * @param response 非成功的 Fetch Response。
 * @returns 可呈现给用户的 ApiError。
 * @throws 无，异常响应统一降级为通用错误。
 */
async function readError(response: Response): Promise<ApiError> {
  const status = response.status;
  try {
    const payload = await response.json();
    const detail = payload?.detail ?? payload?.message;
    if (typeof detail === "string" && detail.trim()) {
      return new ApiError(status, detail);
    }
    if (Array.isArray(detail) && detail.length) {
      const field = detail[0]?.loc?.at(-1);
      return new ApiError(status, typeof field === "string"
        ? `请检查字段「${field}」的格式。` : "请检查填写的内容。");
    }
  } catch {
    // 代理错误页可能包含内部地址，只显示状态，不向用户转发页面内容。
  }
  return new ApiError(status, status === 403 ? "当前账号无此权限。" : `请求未完成（${status}）。`);
}

/**
 * 访问同源后端。字符串请求体默认视为 JSON，上传的 FormData 保留浏览器生成的边界。
 * @param path 以 /api/ 开头的接口路径字符串，或 /health。
 * @param init 可选 RequestInit，可传 AbortSignal、请求头和请求体。
 * @returns 解析后的泛型 T，纯文本接口返回字符串，无内容响应返回 undefined。
 * @throws ApiError 表示非法地址、网络错误、接口错误或 JSON 解析失败；取消请求时透传 AbortError。
 */
export async function api<T = void>(path: string, init: RequestInit = {}): Promise<T> {
  const url = new URL(path, window.location.origin);
  if (!path.startsWith("/") || url.origin !== window.location.origin ||
      (!url.pathname.startsWith("/api/") && url.pathname !== "/health")) {
    throw new ApiError(0, "只能访问本站业务接口。");
  }
  const headers = new Headers(init.headers);
  if (typeof init.body === "string" && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (init.body instanceof FormData) headers.delete("Content-Type");
  const revision = sessionRevision;
  let response: Response;
  try {
    response = await fetch(url, {
      ...init, headers, credentials: "same-origin", mode: "same-origin", cache: "no-store",
    });
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new ApiError(0, "暂时无法连接服务，请检查网络后重试。");
  }
  if (!response.ok) {
    // 登录失败和首次匿名探测都可能返回 401，此时无需提示已登录用户会话过期。
    if (response.status === 401 && revision === sessionRevision &&
        !url.pathname.startsWith("/api/auth/")) notify("expired");
    throw await readError(response);
  }
  if (response.status === 204 || response.status === 205 || init.method === "HEAD") {
    return undefined as T;
  }
  const body = await response.text();
  if (!body) return undefined as T;
  const type = response.headers.get("content-type") ?? "";
  if (type.startsWith("text/html")) throw new ApiError(response.status, "服务返回了网页，请检查接口地址。");
  if (!type.includes("json")) return body as T;
  try {
    return JSON.parse(body) as T;
  } catch {
    throw new ApiError(response.status, "服务返回的数据格式异常。");
  }
}

/**
 * 请求服务端清除 HttpOnly 凭证；网络失败时保留页面并提示用户重试。
 * @returns 无参数，返回操作结束的 Promise<void>。
 * @throws 无，失败会通过会话通知反馈给应用入口。
 */
export async function logout(): Promise<void> {
  if (signingOut) return;
  signingOut = true;
  const revision = sessionRevision;
  try {
    await api("/api/auth/logout", { method: "POST" });
    if (revision === sessionRevision) notify("signed-out");
  } catch (error) {
    if (revision === sessionRevision) {
      notify(error instanceof ApiError && error.status === 401 ? "signed-out" : "logout-error");
    }
  } finally {
    signingOut = false;
  }
}
