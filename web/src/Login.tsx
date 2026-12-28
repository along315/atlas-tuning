import { useState, type FormEvent } from "react";
import { ArrowRight, CircleAlert, Eye, EyeOff, Layers3, LoaderCircle, LockKeyhole, UserRound } from "lucide-react";
import { api, ApiError, type User } from "./api";
import { PRODUCT_ID, PRODUCT_TITLE } from "./config";

/** 同一套登录页以产品短名匹配业务介绍，各产品只需在配置中维护标题和标识。 */
const summaries: Record<string, string> = {
  agentsafety: "追踪每一次请求的风险判断，复核工具调用与审批记录。",
  conversations: "清洗对话、审核样本，将可用内容沉淀为知识与训练语料。",
  evals: "运行回归用例，对比评测版本，追溯每一次失败。",
  harness: "查看智能体执行步骤，核对工具调用与返回结果。",
  gateway: "管理模型路由、调用配额与供应商状态。",
  advisor: "在对话中查找商品资料，让每条建议和报价都有据可查。",
  studio: "从选题到图文创作，在同一处管理稿件和素材版本。",
  assets: "按商品整理图文与视频，快速找到适合当前问题的素材。",
  clips: "从直播回放中定位精彩片段，预览并导出短视频。",
  coach: "用情景练习打磨销售话术，结合逐题反馈复盘表现。",
  tuning: "管理训练数据、模型版本和盲评结果，比较对话风格。",
};

type LoginProps = {
  expired: boolean;
  onSuccess: (user: User) => void;
};

/**
 * 以连续曲线绘制抽象的地形轮廓。所有曲线均为装饰，避免用模拟指标充当业务数据。
 * @returns 无参数，返回本地 SVG 插图。
 * @throws 无。
 */
function AtlasTerrain() {
  const lines = [];
  // 同一组曲线沿纵深逐渐压缩，便于在不同宽度的登录页保持轮廓连续。
  for (let i = 0; i < 46; i += 1) {
    const k = i / 45;
    const path = `M-45 ${174 + k * 245}
      C110 ${185 + k * 290} 190 ${40 + k * 380} 354 ${119 + k * 261}
      S575 ${261 + k * 110} 813 ${-20 + k * 280}`;
    lines.push(<path key={i} d={path} opacity={0.88 - k * 0.67} />);
  }
  return <svg className="atlas-terrain" viewBox="0 0 760 420" aria-hidden="true" preserveAspectRatio="none">
    <defs>
      <linearGradient id="atlas-ridges" x1="0" y1="0" x2="1" y2="0">
        <stop stopColor="#43debd" stopOpacity=".23" />
        <stop offset=".36" stopColor="#60e7cd" stopOpacity=".8" />
        <stop offset=".73" stopColor="#3fdacc" stopOpacity=".32" />
        <stop offset="1" stopColor="#55e6d0" stopOpacity=".8" />
      </linearGradient>
      <radialGradient id="atlas-glow">
        <stop stopColor="#65f8dc" stopOpacity=".4" />
        <stop offset="1" stopColor="#65f8dc" stopOpacity="0" />
      </radialGradient>
    </defs>
    <g fill="none" stroke="url(#atlas-ridges)" strokeWidth="1">{lines}</g>
    <path d="M-45 298 Q120 250 240 140 T500 112 T810 8" stroke="#a0f3e6" strokeWidth="1.5"
      strokeDasharray="3 7" opacity=".64" fill="none" />
    <g transform="translate(240 140)">
      <circle r="62" fill="url(#atlas-glow)" />
      <circle r="19" stroke="#8ce7d3" strokeOpacity=".46" fill="none" />
      <circle r="7" stroke="#befff3" strokeWidth="2" fill="#279e94" />
    </g>
    <g transform="translate(500 112)">
      <circle r="42" fill="url(#atlas-glow)" />
      <circle r="12" stroke="#8ce7d3" strokeOpacity=".46" fill="none" />
      <circle r="5" stroke="#befff3" strokeWidth="2" fill="#279e94" />
    </g>
  </svg>;
}

/**
 * 处理本产品的登录表单，用户名可去除外围空白，密码保持原值且不写入浏览器存储。
 * @param props 包含会话是否过期的布尔值和接收 User 的登录成功回调。
 * @returns 自适应的登录页面。
 * @throws 无，登录失败在表单内提示。
 */
export default function Login({ expired, onSuccess }: LoginProps) {
  const [visible, setVisible] = useState(false);
  const [waiting, setWaiting] = useState(false);
  const [error, setError] = useState("");
  const summary = summaries[PRODUCT_ID.replace(/^atlas-/, "")];

  /**
   * 通过真实身份接口建立 HttpOnly 会话，不向前端保存令牌或密码。
   * @param event React 表单提交事件 FormEvent<HTMLFormElement>。
   * @returns 操作结束的 Promise<void>。
   * @throws 无，身份错误和网络异常均转换为中文提示。
   */
  async function submit(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    if (waiting) return;
    const values = new FormData(event.currentTarget);
    const username = String(values.get("username") ?? "").trim();
    const password = String(values.get("password") ?? "");
    if (!username || !password) {
      setError("请输入用户名和密码。");
      return;
    }
    setError("");
    setWaiting(true);
    try {
      const user = await api<User>("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
        signal: AbortSignal.timeout(20_000),
      });
      onSuccess(user);
    } catch (reason) {
      if (reason instanceof ApiError) {
        setError(reason.status === 401 ? "用户名或密码有误，请重新输入。" : reason.message);
      } else {
        setError("登录请求超时，请稍后重试。");
      }
    } finally {
      setWaiting(false);
    }
  }

  /** 切换密码显示状态，无参数、返回值及异常。 */
  function togglePassword(): void {
    setVisible(!visible);
  }

  /** 用户修改输入后清除上一次提交的错误，无参数、返回值及异常。 */
  function clearError(): void {
    if (error) setError("");
  }

  return <main className="atlas-auth">
    <section className="atlas-auth-hero" aria-labelledby="atlas-product-name">
      <div className="atlas-auth-brand">
        <span><Layers3 size={24} aria-hidden="true" /></span>Atlas
      </div>
      <div className="atlas-auth-intro">
        <h1 id="atlas-product-name">{PRODUCT_TITLE}</h1>
        {summary && <p>{summary}</p>}
      </div>
      <AtlasTerrain />
    </section>
    <section className="atlas-auth-main" aria-labelledby="atlas-sign-in">
      <form className="atlas-auth-form" onSubmit={submit} onInput={clearError} aria-busy={waiting}>
        <h2 id="atlas-sign-in">登录工作台</h2>
        <p className="atlas-auth-hint" role="status">
          {expired ? "登录已过期，请重新登录。" : "请使用分配给你的工作账号登录。"}
        </p>
        <div className="atlas-auth-control">
          <label htmlFor="atlas-username">用户名</label>
          <div className="atlas-auth-input">
            <UserRound size={18} aria-hidden="true" />
            <input id="atlas-username" name="username" type="text" required autoComplete="username"
              placeholder="请输入用户名" autoCapitalize="none" spellCheck={false} readOnly={waiting} />
          </div>
        </div>
        <div className="atlas-auth-control">
          <label htmlFor="atlas-password">密码</label>
          <div className="atlas-auth-input">
            <LockKeyhole size={18} aria-hidden="true" />
            <input id="atlas-password" name="password" type={visible ? "text" : "password"} required
              placeholder="请输入密码" autoComplete="current-password" readOnly={waiting} />
            <button type="button" aria-label={visible ? "隐藏密码" : "显示密码"}
              onClick={togglePassword} className="atlas-auth-toggle">
              {visible ? <EyeOff size={18} aria-hidden="true" /> : <Eye size={18} aria-hidden="true" />}
            </button>
          </div>
        </div>
        {error && <p className="atlas-auth-error" role="alert">
          <CircleAlert size={16} aria-hidden="true" />{error}
        </p>}
        <button className="primary atlas-auth-submit" type="submit" disabled={waiting}>
          {waiting
            ? <><LoaderCircle className="atlas-spin" aria-hidden="true" />正在登录…</>
            : <>登录<ArrowRight aria-hidden="true" /></>}
        </button>
      </form>
    </section>
  </main>;
}
