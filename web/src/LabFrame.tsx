import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Blend, Layers3, ChevronRight, LogOut, Menu, RefreshCw, Store, X, type LucideIcon } from 'lucide-react'
import { api, logout, type User } from './api'

const roles: Record<string, string> = { admin: '管理员', operator: '运营人员', reviewer: '审核员', service: '服务账号', agent: '客服', visitor: '访客' }
export type Page = { name: string, icon: LucideIcon, description: string }
type FrameProps = { user: User, page: Page, pages: Page[], select: (page: Page) => void, refresh: () => void, children: ReactNode, actions?: ReactNode, mode: string }

/**
 * 统一处理店铺身份、窄屏导航与页面焦点。
 * @param props FrameProps，含会话、导航项、当前页、模式、刷新操作及内容。
 * @returns React 工作区节点。
 * @throws 无，退出失败由会话入口处理。
 */
export function LabFrame({ user, page, pages, select, refresh, children, actions, mode }: FrameProps) {
  const [opened, setOpened] = useState(false)
  const menu = useRef<HTMLButtonElement>(null)
  const active = useRef<HTMLButtonElement>(null)
  const title = useRef<HTMLHeadingElement>(null)

  /** 展开导航。无参数，无返回值，不抛异常。 */
  function openMenu() { setOpened(true) }

  /** 收起导航并恢复开关焦点。无参数，无返回值，不抛异常。 */
  function closeMenu() {
    setOpened(false)
    requestAnimationFrame(restoreMenu)
  }

  /** 等待工作区解除惰性后聚焦菜单。无参数，无返回值，不抛异常。 */
  function restoreMenu() { menu.current?.focus() }

  /** 导航结束后读出当前页标题。无参数，无返回值，不抛异常。 */
  function focusTitle() { title.current?.focus() }

  /** 监听移动导航。无参数，返回清理函数或空值，不抛异常。 */
  function watchMenu() {
    if (!opened) return
    active.current?.focus()
    const desktop = window.matchMedia('(min-width: 901px)')
    /** 用键盘退出菜单。参数 event 为原生 KeyboardEvent，无返回值，不抛异常。 */
    function handleEscape(event: KeyboardEvent) { if (event.key === 'Escape') closeMenu() }
    /** 回到桌面时解除工作区锁定。无参数，无返回值，不抛异常。 */
    function resize() { if (desktop.matches) setOpened(false) }
    document.addEventListener('keydown', handleEscape)
    desktop.addEventListener('change', resize)
    /** 卸载本次导航监听。无参数，无返回值，不抛异常。 */
    return function release() {
      document.removeEventListener('keydown', handleEscape)
      desktop.removeEventListener('change', resize)
    }
  }
  useEffect(watchMenu, [opened])

  const links: ReactNode[] = []
  for (const item of pages) {
    /** 应用循环所绑定的页面。无参数，无返回值，不抛异常。 */
    function goToPage() {
      setOpened(false)
      select(item)
      window.scrollTo(0, 0)
      requestAnimationFrame(focusTitle)
    }
    const selected = page === item
    links.push(<button key={item.name} className={'nav-item' + (selected ? ' active' : '')} ref={selected ? active : null}
      aria-current={selected ? 'page' : undefined} onClick={goToPage}><item.icon aria-hidden />{item.name}</button>)
  }
  return <div className={opened ? 'app nav-open' : 'app'} data-product="tuning">
    <aside className="sidebar" id="nav" aria-label="模型训练与对齐导航">
      <div className="brand"><span className="brand-mark"><Layers3 /></span>Atlas
        {opened && <button className="icon-btn frame-end" aria-label="关闭菜单" onClick={closeMenu}><X /></button>}</div>
      <div className="product"><Blend /><strong>模型训练与对齐</strong></div>
      <nav className="nav"><div className="nav-label">模型实验室</div>{links}</nav>
      <div className="sidebar-footer"><span className="avatar">{user.name.slice(0, 1)}</span>
        <div>{user.name}<small>{roles[user.role] ?? user.role}</small></div>
        <button className="icon-btn frame-end" aria-label="退出登录" title="退出登录" onClick={logout}><LogOut /></button>
      </div>
    </aside>
    {opened && <button className="backdrop" aria-label="收起导航" tabIndex={-1} onClick={closeMenu} />}
    <div className="workspace" inert={opened}>
      <header className="topbar">
        <button className="icon-btn menu-toggle" ref={menu} aria-controls="nav" aria-expanded={opened} aria-label="菜单" onClick={openMenu}><Menu /></button>
        <div className="breadcrumb"><span>模型训练与对齐</span><ChevronRight /><strong>{page.name}</strong></div>
        <div className="top-actions">
          <span className="badge info">{mode}</span>
          <span className="frame-shop"><Store size={16} />{user.shop_id}</span>
          <button className="icon-btn" onClick={refresh} title="刷新数据" aria-label="刷新数据"><RefreshCw /></button>
        </div>
      </header>
      <main className="content">
        <div className="page-head"><div><h1 ref={title} tabIndex={-1}>{page.name}</h1><p>{page.description}</p></div>{actions}</div>
        {children}
      </main>
    </div>
  </div>
}

/** 提取公开错误。参数 reason 为未知异常，返回中文消息字符串，无抛出异常。 */
export function explain(reason: unknown) {
  return reason instanceof Error ? reason.message : '请求未完成，请重试。'
}

type State<T> = { path: string, version: number, data?: T, error?: string }

/**
 * 根据接口和刷新次数读取当前会话的资源，取消已经离开的视图请求。
 * @param path string，空路径表示当前不需要读取。
 * @param version number，成功写入或人工刷新后递增。
 * @returns 含泛型数据、加载标志和错误文本的对象。
 * @throws 无，网络异常转为可重试的视图状态。
 */
export function useRead<T>(path: string, version: number) {
  const [state, setState] = useState<State<T>>()
  /** 启动一次读取。无参数，返回取消本次读取的函数或空值，不抛异常。 */
  function read() {
    if (!path) { setState(undefined); return }
    const controller = new AbortController()
    /** 终止无响应的快照读取。无参数、无返回值，不抛异常。 */
    function timeout() {
      controller.abort()
      setState({ path, version, error: '读取超时，请确认服务可用后重试。' })
    }
    const timer = window.setTimeout(timeout, 45000)
    /** 仅接收当前视图的数据。参数 data 为泛型响应 T，无返回值，不抛异常。 */
    function received(data: T) {
      window.clearTimeout(timer)
      if (!controller.signal.aborted) setState({ path, version, data })
    }
    /** 记录请求异常。参数 reason 为未知异常，无返回值，不抛异常。 */
    function failed(reason: unknown) {
      window.clearTimeout(timer)
      if (!controller.signal.aborted) setState({ path, version, error: explain(reason) })
    }
    void api<T>(path, { signal: controller.signal }).then(received, failed)
    /** 中止已离开的查询。无参数，无返回值，不抛异常。 */
    return function cancel() { window.clearTimeout(timer); controller.abort() }
  }
  useEffect(read, [path, version])
  // 目标切换的首次渲染早于副作用，必须同步遮蔽上一个目标的结果。
  const current = state?.path === path && state.version === version ? state : undefined
  return { data: current?.data, error: current?.error, pending: Boolean(path && !current) }
}

/** 格式化比率。参数 value 为零到一的数值，返回百分比字符串，不抛异常。 */
export function percent(value: number) { return Number((value * 100).toFixed(2)) + '%' }

/** 转为本地显示时间。参数 value 为 ISO 时间字符串，返回含秒的字符串，不抛异常。 */
export function when(value: string) {
  return new Date(value).toLocaleString('zh-CN', { hour12: false, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

/** 展示加载和失败。参数 props 含可选字符串错误、布尔加载状态和重试回调，返回状态节点或空值，不抛异常。 */
export function ReadState({ error, pending, retry }: { error?: string, pending: boolean, retry: () => void }) {
  if (error) return <div className="notice danger between" role="alert">{error}<button onClick={retry} type="button">重新加载</button></div>
  return pending ? <div className="loading" role="status">正在读取数据…</div> : null
}
