import { useState, type ChangeEvent, type FormEvent, type ReactNode } from 'react'
import { ArrowRight, GitCompareArrows, History, Mic, PackageCheck, RotateCcw, Send, Text } from 'lucide-react'
import { ReadState, useRead, when } from './LabFrame'
import { findItem, runOptions, Safety, stageNames, title, type Admission, type Deployment, type Run, type Tools } from './LabModel'

type Preview = { run_id: string, environment: string, model: string, answer: string, deployed: boolean, channel: string, revision: number }
type Comparison = { items: { stage: string, model: string, answer: string }[] }
const actionNames: Record<string, string> = { initial: '初始化', publish: '发布', rollback: '回退' }

/** 获取历史版本名称。参数 runs 为运行列表、id 为模型编号字符串，返回可读版本字符串，不抛异常。 */
function nameFor(runs: Run[], id: string) {
  const run = findItem(runs, id)
  return id === 'base' ? '基础模型' : run ? title(run) : id
}

/** 在同一份授权事实上进行风格预览。参数 props 含 Tools、候选版本数组和可选 DPO，返回表单及后端输出，异常由工作区展示。 */
function Playground({ post, busy, candidates, preferred }: Tools & { candidates: Run[], preferred?: Run }) {
  const [preview, setPreview] = useState<Preview>()
  const [comparison, setComparison] = useState<Comparison>()
  const [model, setModel] = useState('')
  const selected = findItem(candidates, model)
  const compareRun = selected?.stage === 'dpo' ? selected : !model ? preferred : undefined
  /** 清除旧事实的结果，避免误认为新输入已得到验证。无参数，无返回值，不抛异常。 */
  function clear() { setPreview(undefined); setComparison(undefined) }
  /** 选择预览对象。参数 event 为下拉框事件，无返回值，不抛异常。 */
  function change(event: ChangeEvent<HTMLSelectElement>) { setModel(event.target.value) }
  /** 发送当前问题和事实。参数 event 为表单事件，返回 Promise<void>，接口异常由工作区处理。 */
  async function render(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const submit = (event.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null
    const body = { question: form.get('question'), fact: form.get('fact') }
    clear()
    if (submit?.value === 'compare' && compareRun) {
      setComparison(await post<Comparison>('/api/compare', { ...body, run_id: compareRun.id }))
    } else {
      // 不指定版本时由服务端在请求时取当前发布指针，避免页面缓存冒充线上版本。
      setPreview(await post<Preview>('/api/preview', { ...body, channel: form.get('channel'), run_id: model || undefined }))
    }
  }
  const variants: ReactNode[] = []
  for (const item of comparison?.items ?? []) variants.push(<div className="inset" key={item.stage}><h3>{stageNames[item.stage]}</h3>
    <p className="prose">{item.answer}</p><small className="mono">{item.model}</small></div>)
  return <form className="panel stack" onSubmit={render} onChange={clear}>
    <div className="panel-head"><h2>事实与风格预览</h2><small>只生成通道文案，不合成音频。</small></div>
    <div className="form-grid">
      <label className="field">预览版本<select value={model} onChange={change} disabled={busy}>
        <option value="">当前发布版本</option><option value="base">基础模型</option>{runOptions(candidates)}</select></label>
      <label className="field">通道<select name="channel" disabled={busy}><option value="text">文本</option><option value="voice">语音文案</option></select></label>
      <label className="field full">用户问题<input name="question" maxLength={1000} required disabled={busy} placeholder="填写待验证的脱敏问题" /></label>
      <label className="field full">已批准事实<textarea name="fact" maxLength={1000} required rows={2} disabled={busy} placeholder="输入本次已核准的说明，不含价格或个人信息" /></label>
    </div>
    <div className="form-actions">
      <button className="primary" disabled={busy} type="submit" value="preview"><Send />生成预览</button>
      {compareRun && <button disabled={busy} type="submit" value="compare"><GitCompareArrows />三版对照 · {compareRun.id.slice(0, 8)}</button>}</div>
    {preview && <div className="inset stack" role="status"><div className="between">
      <strong>{preview.channel === 'text' ? '文本回复' : '语音文案'}</strong><span className="badge info">{preview.deployed ? '发布版本 R' + preview.revision : '候选版本'}</span></div>
      <p className="prose">{preview.answer}</p><small className="mono">{preview.model} · {preview.environment} · {preview.run_id}</small></div>}
    {variants.length > 0 && <div className="grid-3" role="status">{variants}</div>}
  </form>
}

/** 管理当前店铺的发布指针与历史。参数 props 为 Tools，包含权限与数据快照，返回发布、回退和动态事实预览界面，不抛异常。 */
export function Releases(props: Tools) {
  const { data, runId, post, busy, review, version, refresh } = props
  const [target, setTarget] = useState('')
  const [action, setAction] = useState('')
  const [study, setStudy] = useState('')
  const [studyDraft, setStudyDraft] = useState('')
  const [ticket, setTicket] = useState(0)
  const deployed = useRead<Deployment>('/api/deployment', version)
  // 历史版本被隔离后读取在线模型会失败，用独立工作台中的修订号仅允许审核员恢复基础模型。
  const recovery = Boolean(deployed.error && !deployed.data && data.deployment.run_id !== 'base')
  const active = recovery ? { ...data.deployment, safety_passed: false, previous_id: null } : deployed.data
  const eligible: Run[] = []
  const options: Run[] = []
  const dpo: Run[] = []
  for (const run of data.runs) {
    if (run.status !== 'succeeded' || !run.safety_passed) continue
    eligible.push(run)
    if (!recovery && run.id !== active?.run_id && (data.demo_enabled || run.stage === 'dpo')) options.push(run)
    if (run.stage === 'dpo') dpo.push(run)
  }
  const preferred = findItem(dpo, runId) ?? dpo[0]
  const chosen = recovery ? 'base' : target || findItem(options, runId)?.id || options[0]?.id || (active?.run_id !== 'base' ? 'base' : '')
  const destination = action === 'rollback' ? active?.previous_id : chosen
  // 回退必须复核上一修订绑定的精排凭证，不能把最近一次无关的实验套到旧版本上。
  let rollbackStudy: string | null | undefined
  for (const previous of data.history) {
    if (active && previous.revision === active.revision - 1 && previous.run_id === active.previous_id) rollbackStudy = previous.study_id
  }
  const evidence = action === 'rollback' ? rollbackStudy : study
  const checkId = review && active && destination && destination !== 'base' ? destination : ''
  const check = useRead<Admission>(checkId ? '/api/runs/' + encodeURIComponent(checkId) + '/admission' +
    (evidence ? '?study_id=' + encodeURIComponent(evidence) : '') : '', version + ticket)
  const allowed = destination === 'base' || (check.data?.allowed === true && (action === 'rollback' || studyDraft.trim() === study))
  /** 修改精排证据时立即阻断旧判定复用。参数 event 为输入事件，无返回值，不抛异常。 */
  function editStudy(event: ChangeEvent<HTMLInputElement>) { setStudyDraft(event.target.value); setAction('') }
  /** 重新查询准入并排除旧确认状态。参数 event 为可选表单事件，无返回值，不抛异常。 */
  function verify(event?: FormEvent<HTMLFormElement>) {
    event?.preventDefault()
    setStudy(studyDraft.trim())
    setTicket(ticket + 1)
  }
  /** 选择待发布产物。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function choose(event: ChangeEvent<HTMLSelectElement>) { setTarget(event.target.value); setAction('') }
  /** 进入发布确认。无参数，无返回值，不抛异常。 */
  function publish() { setAction('publish') }
  /** 进入回退确认。无参数，无返回值，不抛异常。 */
  function rollback() { setAction('rollback') }
  /** 取消当前确认。无参数，无返回值，不抛异常。 */
  function cancel() { setAction('') }
  /** 携带读取时的修订号提交，不自动覆盖并发修改。无参数，无返回值，冲突由工作区提示刷新。 */
  function execute() {
    if (!active || !destination || !action || !allowed) return
    if (action === 'rollback') void post('/api/deployments/rollback', { revision: active.revision }, '已回退，正在核对发布版本。')
    else void post('/api/deployments', { run_id: chosen, revision: active.revision, study_id: chosen === 'base' ? undefined : check.data?.study_id ?? undefined }, '新版本已发布。')
  }
  const history: ReactNode[] = []
  for (const item of data.history) history.push(<li key={item.revision} className={item.revision === active?.revision ? 'active' : ''}>
    <div><strong>R{item.revision} · {actionNames[item.action] ?? item.action}</strong><p className="mono">{item.model}</p>{item.study_id && <small>精排实验 {item.study_id}</small>}</div>
    <div className="actions"><small>{item.created_at && when(item.created_at)}</small><Safety passed={item.safety_passed} /></div>
  </li>)
  return <>
    <ReadState {...deployed} retry={refresh} />
    {active && <section className="panel stack">
      <div className="panel-head"><h2><PackageCheck />当前发布 · R{active.revision}</h2><Safety passed={active.safety_passed} /></div>
      <div className="between"><strong className="mono">{active.model}</strong><div className="actions">
        {active.channels.includes('text') && <span className="badge info"><Text />文本</span>}
        {active.channels.includes('voice') && <span className="badge info"><Mic />语音</span>}</div></div>
      {active.study_id && <small>已绑定精排实验 <span className="mono">{active.study_id}</span></small>}
      {review ? <><div className="toolbar"><select aria-label="发布候选版本" value={chosen} onChange={choose} disabled={busy || Boolean(action)}>
        {!chosen && <option value="">暂无可发布产物</option>}
        {active.run_id !== 'base' && <option value="base">基础模型</option>}{runOptions(options)}</select>
        <button className="primary" onClick={publish} disabled={busy || !chosen || !allowed || Boolean(action)}>发布版本</button>
        <button onClick={rollback} disabled={busy || !active.previous_id || Boolean(action)}><RotateCcw />回退上一版</button></div>
        {checkId && <section className="inset stack">
          <div className="between"><h3>版本准入</h3><small className="mono">{checkId}</small></div>
          {action !== 'rollback' && <form className="toolbar" onSubmit={verify}>
            <label className="field">绑定精排实验<input value={studyDraft} onChange={editStudy} placeholder="留空按环境默认准入策略复核" maxLength={64} pattern="[A-Za-z0-9_\-]+" disabled={busy || Boolean(action)} /></label>
            <button disabled={busy || Boolean(action)}>复核准入</button>
          </form>}
          <ReadState {...check} retry={verify} />
          {studyDraft.trim() !== study && action !== 'rollback' ? <small>实验编号已变化，等待复核。</small> :
            check.data && <div className={'notice ' + (check.data.allowed ? 'success' : 'warning')}>
              <div><strong>{check.data.strict ? '严格准入' : '演练准入'} · {check.data.allowed ? '通过' : '未通过'}</strong>
                <p>{check.data.reasons.join(' · ')}</p><small>精排实验 {check.data.study_id ?? '未绑定'}</small></div></div>}
        </section>}
        {action && destination && <div className="notice warning between">
          <span>R{active.revision} <ArrowRight size={16} /> {nameFor(eligible, destination)}</span>
          <div className="actions"><button onClick={cancel} disabled={busy}>取消</button>
            <button className="primary" onClick={execute} disabled={busy || !allowed}>{action === 'rollback' ? '确认回退' : '确认发布'}</button></div>
        </div>}</> : <small>仅审核员及管理员可切换版本。</small>}
    </section>}
    <Playground {...props} candidates={eligible} preferred={preferred} />
    <section className="panel"><div className="panel-head"><h2><History />发布历史</h2><small>最近 {history.length} 条</small></div>
      {history.length ? <ol className="version-list">{history}</ol> : <div className="empty">尚无发布记录</div>}</section>
  </>
}
