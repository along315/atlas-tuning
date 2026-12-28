import { useEffect, useRef, useState, type ChangeEvent, type FormEvent, type ReactNode } from 'react'
import { Activity, ArrowRight, ChevronRight, Cpu, FlaskConical, Play, RotateCcw, ScrollText, Send } from 'lucide-react'
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { dataOptions, findItem, runOptions, runStates, Safety, stageNames, type Backend, type Run, type Tools, type Evaluation } from './LabModel'
import { api } from './api'
import { explain, ReadState, useRead, when } from './LabFrame'

/** 展示实际持久化的各轮损失。参数 props 包含 Run 对象，返回图表、逐轮数值和实验日志节点，不抛异常。 */
function Trend({ run }: { run: Run }) {
  const last = run.metrics.at(-1)
  const series: ReactNode[] = []
  let hasValidation = false
  for (const m of run.metrics) {
    if (m.val_loss !== null) hasValidation = true
    series.push(<tr key={m.epoch}><td>{m.epoch}</td><td className="num">{m.loss}</td><td className="num">{m.val_loss ?? '无验证样本'}</td></tr>)
  }
  return <div className="stack">
    <div className="between">
      <div className="loss-summary">
        <div><small>训练损失</small><strong>{last?.loss.toFixed(5) ?? '—'}</strong></div>
        <div><small>验证损失</small><strong>{last?.val_loss?.toFixed(5) ?? '—'}</strong></div>
        <div><small>已记录轮次</small><strong>{run.metrics.length}<small> / {run.epochs}</small></strong></div>
      </div>
      {run.status === 'succeeded' ? <Safety passed={run.safety_passed} /> : <span className="badge warning">{runStates[run.status]}</span>}
    </div>
    {last ? <>
      <div className="chart" aria-label="逐轮训练和验证损失">
        <ResponsiveContainer width="100%" height={218} minWidth={0}>
          <LineChart data={run.metrics} margin={{ top: 12, right: 18, bottom: 0, left: 0 }}>
            <CartesianGrid vertical={false} strokeDasharray="4 5" />
            <XAxis dataKey="epoch" axisLine={false} tickLine={false} tickMargin={9} minTickGap={12} />
            <YAxis width={50} axisLine={false} tickLine={false} domain={['auto', 'auto']} />
            <Tooltip isAnimationActive={false} />
            <Line dataKey="loss" name="训练损失" stroke="var(--series-1)" strokeWidth={2.5} dot={{ r: 3 }} isAnimationActive={false} />
            {hasValidation && <Line dataKey="val_loss" name="验证损失" stroke="var(--series-2)" strokeDasharray="6 4" strokeWidth={2.2} dot={{ r: 2.5 }} isAnimationActive={false} />}
          </LineChart>
        </ResponsiveContainer>
      </div>
      <div className="legend"><span><i className="swatch" style={{ background: 'var(--series-1)' }} /> 训练损失</span>
        {hasValidation ? <span><i className="swatch" style={{ background: 'var(--series-2)' }} /> 验证损失</span> : <span>无验证样本</span>}
        <span>横轴为训练轮次</span></div>
    </> : <div className="empty">此实验尚无损失记录</div>}
    {run.error && <div className="notice danger">{run.error}</div>}
    <details><summary>逐轮数值与训练日志</summary>
      <div className="table-wrap"><table><thead><tr><th>轮次</th><th className="num">训练损失</th><th className="num">验证损失</th></tr></thead><tbody>{series}</tbody></table></div>
      <pre>{run.logs.join('\n') || '暂无日志'}</pre></details>
    <details><summary>模型产物与版本关系</summary>
      <dl className="kv"><dt>模型</dt><dd>{run.model}</dd><dt>实验 ID</dt><dd className="mono">{run.id}</dd>
        <dt>父版本</dt><dd className="mono">{run.parent_id ?? '基础模型'}</dd><dt>数据集</dt><dd className="mono">{run.dataset_id}</dd>
        <dt>数据摘要</dt><dd className="mono">{run.digest}</dd><dt>尝试次数</dt><dd>{run.attempt}</dd>
        <dt>执行器</dt><dd>{run.backend === 'llamafactory' ? 'LLaMA-Factory' : 'CPU 对照'}</dd>
        <dt>产物</dt><dd className="mono">{run.artifact ?? '尚未生成'}</dd></dl>
      {run.manifest && Object.keys(run.manifest).length > 0 && <><h3>产物校验清单</h3><pre>{JSON.stringify(run.manifest, null, 2)}</pre></>}</details>
  </div>
}

/** 呈现评测服务返回的登记与三阶段证据。参数 props 含 Evaluation 回执，返回可追溯结果节点，不抛异常。 */
function EvaluationReceipt({ receipt }: { receipt: Evaluation }) {
  const rows: ReactNode[] = []
  for (const item of receipt.comparison) {
    let check
    for (const record of receipt.diagnostic?.items ?? []) if (record.model === item.model) check = record
    rows.push(<div className="inset" key={item.stage}><strong>{stageNames[item.stage]}</strong><p>{item.answer}</p>
      {check && <small>{check.fact_retained ? '事实保留' : '事实缺失'} · {check.sensitive_output ? '敏感输出' : '无敏感输出'}</small>}</div>)
  }
  return <section className="panel stack"><div className="panel-head"><h2>评测回执</h2><span className="badge neutral">仅诊断 · 不授权发布</span></div>
    <dl className="kv"><dt>用例编号</dt><dd className="mono">{receipt.case_id}</dd>
      {receipt.diagnostic?.id && <><dt>报告编号</dt><dd className="mono">{receipt.diagnostic.id}</dd><dt>三阶段检查</dt><dd>{receipt.diagnostic.passed ? '通过' : '未通过'}</dd></>}
    </dl><div className={rows.length === 3 ? 'grid-3' : 'grid-2'}>{rows}</div></section>
}

/** 创建浏览器端幂等标识。无参数，返回随机十六进制字符串，浏览器禁用随机源时抛出 DOMException。 */
function requestKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  let token = ''
  for (const byte of bytes) token += byte.toString(16).padStart(2, '0')
  return token
}

/**
 * 维护训练阶段、可用父版本及实验回看。
 * @param props Tools 对象，含权限、数据快照、选择状态和写入回调。
 * @returns 训练配置、趋势和历史列表的 React 节点。
 * @throws 无，接口错误在工作区呈现。
 */
export function Training({ data, datasetId, chooseDataset, runId, chooseRun, version, refresh, post, train, busy, go, proof }: Tools) {
  const active = findItem(data.runs, runId) ?? data.runs[0]
  const [backend, setBackend] = useState<Backend>('cpu')
  const factory = backend === 'llamafactory'
  const [stage, setStage] = useState('sft')
  const [filter, setFilter] = useState('')
  const [parentId, setParentId] = useState('')
  const [epochs, setEpochs] = useState('8')
  const previous = useRef<{ signature: string, key: string } | null>(null)
  const dataset = findItem(data.datasets, datasetId) ?? data.datasets[0]
  const parents: Run[] = []
  for (const run of data.runs) if (run.status === 'succeeded' && run.safety_passed && run.stage === 'sft' && run.dataset_id === dataset?.id && (run.backend ?? 'cpu') === backend && run.digest === dataset.digest) parents.push(run)
  const parent = findItem(parents, parentId) ?? parents[0]
  const read = useRead<Run>(active ? '/api/runs/' + encodeURIComponent(active.id) : '', version)
  const [latest, setLatest] = useState<Run>()
  const [pollError, setPollError] = useState('')
  const run = latest && latest.id === read.data?.id && latest.attempt === read.data.attempt ? latest : read.data
  const queued = run?.status === 'queued' || run?.status === 'running'
  const watchId = queued ? run?.id : undefined
  /** 在当前实验有活动租约或排队时串行轮询，避免旧响应覆盖新选择。无参数，返回清理函数或空值，不抛异常。 */
  function watch() {
    setPollError('')
    if (!watchId) return
    const controller = new AbortController()
    let timer = window.setTimeout(update, 4000)
    /** 查询本次实验，终态交由工作区重读所有依赖。无参数，返回 Promise<void>，故障保留最近快照。 */
    async function update() {
      if (!watchId) return
      try {
        const next = await api<Run>('/api/runs/' + encodeURIComponent(watchId), {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(30000)])
        })
        if (controller.signal.aborted) return
        setLatest(next)
        if (next.status === 'queued' || next.status === 'running') timer = window.setTimeout(update, 4000)
        else refresh()
      } catch (error) {
        if (!controller.signal.aborted) setPollError(explain(error))
      }
    }
    /** 离开实验时停止下一次查询。无参数、无返回值，不抛异常。 */
    return function stop() { controller.abort(); window.clearTimeout(timer) }
  }
  useEffect(watch, [watchId, version])
  const cpu = data.config.cpu

  /** 切换执行器时丢弃不兼容父版本。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function switchBackend(event: ChangeEvent<HTMLSelectElement>) {
    setBackend(event.target.value === 'llamafactory' ? 'llamafactory' : 'cpu')
    setParentId('')
  }
  /** 请求停止当前本地训练队列作业。无参数，无返回值，失败由工作区提示。 */
  function cancel() {
    if (run?.backend === 'llamafactory' && queued) void post('/api/runs/' + encodeURIComponent(run.id) + '/cancel', undefined, '已提交取消请求，正在核对任务状态。')
  }
  /** 切换同店数据集并丢弃旧父版本。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function changeDataset(event: ChangeEvent<HTMLSelectElement>) { chooseDataset(event.target.value); setParentId('') }
  /** 指定 SFT 父版本。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function changeParent(event: ChangeEvent<HTMLSelectElement>) { setParentId(event.target.value) }
  /** 选择回看实验。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function changeRun(event: ChangeEvent<HTMLSelectElement>) { chooseRun(event.target.value) }
  /** 限制历史记录阶段。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function changeFilter(event: ChangeEvent<HTMLSelectElement>) { setFilter(event.target.value) }
  /** 编辑训练轮数。参数 event 为数字框变更事件，无返回值，不抛异常。 */
  function changeEpochs(event: ChangeEvent<HTMLInputElement>) { setEpochs(event.target.value) }
  /** 选择监督微调。无参数，无返回值，不抛异常。 */
  function sft() { setStage('sft') }
  /** 选择偏好对齐。无参数，无返回值，不抛异常。 */
  function dpo() { setStage('dpo') }
  /** 进入数据准备。无参数，无返回值，不抛异常。 */
  function datasets() { go(1) }
  /** 进入当前版本的盲评。无参数，无返回值，不抛异常。 */
  function blind() { go(3) }
  /** 训练并定位真实产物。参数 event 为表单提交事件，返回 Promise<void>，请求异常由工作区收集。 */
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!dataset || (factory && !data.trainer?.enabled) || (stage === 'dpo' && !parent)) return
    const payload = { backend: data.trainer ? backend : undefined, dataset_id: dataset.id, stage, epochs: Number(epochs), parent_id: stage === 'dpo' ? parent.id : undefined }
    const signature = JSON.stringify(payload)
    // 网络断开后相同参数的重试必须保留请求编号，服务端可返回已提交的结果。
    if (previous.current?.signature !== signature) previous.current = { signature, key: requestKey() }
    const result = await post<Run>('/api/runs', { ...payload, request_id: previous.current.key }, '训练任务已提交，已更新实验记录。')
    if (result) {
      previous.current = null
      chooseRun(result.id)
    }
  }
  /** 尝试恢复失效或失败的任务。无参数，返回 Promise<void>，异常由工作区收集。 */
  async function retry() {
    if (!run) return
    const result = await post<Run>('/api/runs/' + run.id + '/retry', undefined, '已重新读取任务状态。')
    if (result) chooseRun(result.id)
  }
  /** 将脱敏样本交给评测服务。无参数，无返回值，异常由工作区收集。 */
  function evaluate() {
    if (run) void post('/api/runs/' + run.id + '/evaluate', {}, '已向智能体评测提交脱敏用例。')
  }
  /** 将当前 SFT 设为下一次对齐的父版本。无参数，无返回值，不抛异常。 */
  function align() {
    if (!run) return
    setBackend(run.backend ?? 'cpu')
    chooseDataset(run.dataset_id)
    setParentId(run.id)
    setStage('dpo')
    window.scrollTo(0, 0)
  }
  const rows: ReactNode[] = []
  for (const item of data.runs) {
    if (filter && filter !== item.stage) continue
    /** 选取历史实验并回到曲线。无参数，无返回值，不抛异常。 */
    function inspect() { chooseRun(item.id); window.scrollTo(0, 0) }
    const state = run?.id === item.id ? run : item
    rows.push(<tr key={item.id} className={active?.id === item.id ? 'selected' : ''}>
      <td><strong>{item.stage.toUpperCase()}</strong> · {item.backend === 'llamafactory' ? 'LLaMA-Factory' : 'CPU'} <span className="mono muted">{item.id.slice(0, 8)}</span></td>
      <td className="wrap">{findItem(data.datasets, item.dataset_id)?.name ?? item.dataset_id}</td>
      <td>{when(item.created_at)}</td><td className="num">{item.epochs}</td><td className="num">{state.loss?.toFixed(5) ?? '—'}</td>
      <td><span className={'status ' + (state.status === 'succeeded' ? 'success' : state.status === 'failed' ? 'danger' : 'info')}>{runStates[state.status]}</span></td>
      <td><button className="link" onClick={inspect}>查看实验<ChevronRight /></button></td></tr>)
  }
  return <>
    <div className="tuning-layout">
      <form className="panel stack train-form" onSubmit={submit}>
        <div className="panel-head"><h2><FlaskConical />新实验配置</h2><span className="badge info"><Cpu />{factory ? '本地队列' : 'CPU'}</span></div>
        <label className="field">训练执行器<select value={backend} onChange={switchBackend} disabled={busy}>
          <option value="cpu">CPU 风格分类对照</option><option value="llamafactory">LLaMA-Factory · 本地 QLoRA</option>
        </select></label>
        {factory && <div className={'notice ' + (data.trainer?.enabled ? 'info' : 'warning')}>
          {data.trainer?.reason || (data.trainer?.enabled ? '本地队列已开放，等待工作进程领取作业。' : '此服务未开放本地训练队列。')}</div>}
        <div className="segmented"><button type="button" aria-pressed={stage === 'sft'} onClick={sft}>SFT 监督微调</button>
          <button type="button" aria-pressed={stage === 'dpo'} onClick={dpo}>DPO 偏好对齐</button></div>
        {dataset ? <>
          <label className="field">数据集<select value={dataset.id} onChange={changeDataset}>{dataOptions(data.datasets)}</select></label>
          <div className="split-counts">{dataset.train} 训练 · {dataset.validation} 验证 · {dataset.blind} 盲测
            <div className="risk-strip"><i style={{ width: dataset.train / dataset.total * 100 + '%' }} /><i style={{ width: dataset.validation / dataset.total * 100 + '%' }} /><i style={{ width: dataset.blind / dataset.total * 100 + '%' }} /></div></div>
          {stage === 'dpo' && (parent ? <label className="field">SFT 父版本<select value={parent.id} onChange={changeParent}>{runOptions(parents)}</select></label>
            : <div className="notice warning">此数据集还没有成功的 SFT 实验。</div>)}
          <label className="field">训练轮数<input type="number" required min={1} max={30} value={epochs} onChange={changeEpochs} /></label>
          {factory ? <div className="inset"><b>{data.config.model}</b><p className="help">QLoRA · rank {data.config.rank} · α {data.config.alpha} · 学习率 {data.config.learning_rate}</p></div> :
          <div className="inset"><b>{cpu.model}</b><p className="help">学习率 {cpu.learning_rate} · {cpu.classes} 类表达风格{stage === 'dpo' && ' · β ' + cpu.beta}</p></div>}
          {train ? <button className="primary wide" aria-busy={busy} disabled={busy || !dataset.train || (factory && !data.trainer?.enabled) || (stage === 'dpo' && (!parent || !dataset.dpo))}><Play />{busy ? '正在处理…' : (factory ? '提交本地队列 · ' : '启动') + stageNames[stage]}</button>
            : <small>仅运营人员与管理员可提交训练。</small>}
        </> : <button type="button" onClick={datasets}>准备首个数据集<ArrowRight /></button>}
      </form>
      <section className="panel stack">
        <div className="panel-head"><h2><Activity />损失曲线</h2>
          {active && <div className="actions"><select aria-label="查看实验曲线" value={active.id} onChange={changeRun}>{runOptions(data.runs)}</select></div>}</div>
        <ReadState {...read} retry={refresh} />
        {run && <><Trend run={run} /><div className="actions">
          {pollError && <div className="notice danger" role="alert">{pollError}</div>}
          {queued && <button onClick={refresh}>刷新任务状态</button>}
          {train && queued && run.backend === 'llamafactory' && <button disabled={busy} onClick={cancel}>取消本地作业</button>}
          {train && run.status !== 'queued' && run.status !== 'succeeded' && <button onClick={retry} disabled={busy || (run.status === 'running' && run.lease_until * 1000 > Date.now())}><RotateCcw />{run.status === 'failed' ? '重试失败任务' : run.status === 'cancelled' ? '重新排队' : '恢复过期任务'}</button>}
          {run.status === 'succeeded' && <button onClick={evaluate} disabled={busy}><Send />提交评测</button>}
          {run.status === 'succeeded' && run.stage === 'sft' && train && <button onClick={align}>接续 DPO<ArrowRight /></button>}
          {run.status === 'succeeded' && run.stage === 'dpo' && <button onClick={blind}>查看盲评<ArrowRight /></button>}</div></>}
        {!active && <div className="empty">训练完成后可查看每轮损失与模型版本。</div>}
      </section>
    </div>
    {proof && proof.id === run?.id && <EvaluationReceipt receipt={proof.receipt} />}
    <section className="panel"><div className="panel-head"><h2><ScrollText />实验记录</h2><div className="actions">
      <select aria-label="筛选实验阶段" value={filter} onChange={changeFilter}><option value="">全部阶段</option><option value="sft">SFT</option><option value="dpo">DPO</option></select></div></div>
      {rows.length ? <div className="table-wrap"><table><thead><tr><th>实验</th><th>数据集</th><th>创建时间</th><th className="num">轮数</th><th className="num">最终损失</th><th>状态</th><th>详情</th></tr></thead><tbody>{rows}</tbody></table></div>
        : <div className="empty">没有对应实验</div>}</section>
  </>
}
