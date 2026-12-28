import { useState, type ChangeEvent, type FormEvent, type ReactNode } from 'react'
import { ArrowRight, Blocks, Database, Download, FileCode2, Files, ListFilter, ShieldAlert } from 'lucide-react'
import { dataOptions, findItem, type Dataset, type Recipe, type Sample, type Tools } from './LabModel'
import { explain, ReadState, useRead, when } from './LabFrame'
import { api } from './api'

const splitNames: Record<string, string> = { train: '训练', validation: '验证', blind: '盲测' }

/** 按训练阶段展示可导出的配方。参数 props 含 Tools 工具及字符串路径，返回外部配置与下载区域，异常显示在组件中。 */
function Recipes({ data, path, version, refresh, train }: Tools & { path: string }) {
  const [stage, setStage] = useState('')
  const [error, setError] = useState('')
  const [downloading, setDownloading] = useState(false)
  const config = data.config
  const read = useRead<Recipe>(stage ? path + '/recipe?stage=' + stage : '', version)
  const recipe = read.data
  /** 载入指定阶段配置。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function choose(event: ChangeEvent<HTMLSelectElement>) { setStage(event.target.value) }
  /** 获取同源二进制包并释放临时链接。无参数，返回 Promise<void>，下载失败转为可见错误。 */
  async function download() {
    setDownloading(true)
    setError('')
    try {
      // 通用 API 封装按文本读取响应，压缩包需要保留原始字节并避免错误页被保存成文件。
      const response = await fetch(path + '/bundle', { credentials: 'same-origin', mode: 'same-origin', cache: 'no-store' })
      if (!response.ok) {
        if (response.status === 401) await api('/api/auth/me')
        const payload = await response.json()
        throw new Error(typeof payload.detail === 'string' ? payload.detail : '导出失败，请核对样本和权限。')
      }
      if (!response.headers.get('content-type')?.includes('zip')) throw new Error('未收到有效的训练压缩包。')
      const link = document.createElement('a')
      link.href = URL.createObjectURL(await response.blob())
      link.download = 'atlas-' + path.split('/').at(-1) + '.zip'
      link.click()
      /** 延迟释放下载资源。无参数，无返回值，不抛异常。 */
      function cleanup() { URL.revokeObjectURL(link.href) }
      window.setTimeout(cleanup, 1000)
    } catch (reason) { setError(explain(reason)) }
    finally { setDownloading(false) }
  }
  return <section className="panel stack">
    <div className="panel-head"><h2><FileCode2 />外部训练配方</h2><span className="badge neutral">配置参考 · 未执行</span></div>
    <div className="grid-2">
      <div className="inset"><h3>{config.model}</h3><p>QLoRA · {config.quantization_bit} bit · rank {config.rank} · α {config.alpha} · 学习率 {config.learning_rate}</p></div>
      <div className="inset"><h3>{config.cloud.model}</h3><p>LoRA · rank {config.cloud.rank} · 学习率 {config.cloud.learning_rate}</p><small>{config.cloud.reason}</small></div>
    </div>
    <div className="between"><div className="actions"><select aria-label="查看训练配方" value={stage} onChange={choose}>
      <option value="">选择配方阶段</option><option value="sft">SFT 配方</option><option value="dpo">DPO 配方</option></select></div>
      {train && <button onClick={download} disabled={downloading}><Download />{downloading ? '正在下载…' : '下载 LLaMA-Factory 训练包'}</button>}</div>
    {error && <div className="notice danger" role="alert">{error}</div>}
    <ReadState {...read} retry={refresh} />
    {recipe && <><p>预计显存 {recipe.resources.estimated_vram_gib} GiB · 磁盘 {recipe.resources.disk_gib} GiB。{recipe.resources.assumptions}</p>
      {!recipe.ready && <div className="notice warning">此分区缺少训练数据，下载包不包含该阶段的执行配置。</div>}<pre>{recipe.commands.join('\n')}</pre><details><summary>查看完整配置</summary><pre>{JSON.stringify(recipe.config, null, 2)}</pre></details></>}
  </section>
}

/** 提供数据快照导入、拆分核查与来源追溯。参数 props 为 Tools 对象，返回数据准备工作区，接口异常由通用状态处理。 */
export function Datasets(props: Tools) {
  const { data, train, busy, post, datasetId, chooseDataset, version, refresh, go } = props
  const [source, setSource] = useState(data.demo_enabled ? 'synthetic' : 'p02')
  /** 切换导入来源，只有工坊已审核数据可选择交换格式。参数 event 为选择事件，无返回值，不抛异常。 */
  function switchSource(event: ChangeEvent<HTMLSelectElement>) { setSource(event.target.value) }
  const [split, setSplit] = useState('')
  const [search, setSearch] = useState('')
  const dataset = findItem(data.datasets, datasetId) ?? data.datasets[0]
  const path = dataset ? '/api/datasets/' + encodeURIComponent(dataset.id) : ''
  const read = useRead<Dataset & { samples: Sample[] }>(path, version)
  const rows: ReactNode[] = []
  for (const s of read.data?.samples ?? []) {
    if (split && s.split !== split) continue
    if (![s.question, s.conversation, s.source, s.id].join(' ').toLowerCase().includes(search.trim().toLowerCase())) continue
    rows.push(<tr key={s.id}><td><span className={'badge ' + (s.split === 'blind' ? 'warning' : s.split === 'validation' ? 'info' : 'success')}>{splitNames[s.split]}</span></td>
      <td className="wrap">{s.question}<br /><small className="mono">{s.id}</small></td>
      <td className="wrap"><span className="mono">{s.source}</span><br /><small>会话 {s.conversation}</small><br /><small>拆分组 {s.group}</small></td>
      <td className="num">{s.turns}</td><td>{s.preference ? dataset.source === 'synthetic' ? '演示标注' : '已标注' : '无偏好对'}</td></tr>)
  }
  /** 切换数据快照。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function choose(event: ChangeEvent<HTMLSelectElement>) { chooseDataset(event.target.value); setSplit(''); setSearch('') }
  /** 选择分区。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function filter(event: ChangeEvent<HTMLSelectElement>) { setSplit(event.target.value) }
  /** 按来源或问题定位。参数 event 为输入框变更事件，无返回值，不抛异常。 */
  function query(event: ChangeEvent<HTMLInputElement>) { setSearch(event.target.value) }
  /** 从选定来源建立新快照。参数 event 为表单事件，返回 Promise<void>，异常由工作区展示。 */
  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const item = await post<Dataset>('/api/datasets', Object.fromEntries(fields), '数据快照已创建。')
    if (item) chooseDataset(item.id)
  }
  /** 用选中的数据进入训练。无参数，无返回值，不抛异常。 */
  function start() { if (dataset) { chooseDataset(dataset.id); go(0) } }
  const manifests: ReactNode[] = []
  for (const [format, manifest] of Object.entries(dataset?.exports ?? {})) manifests.push(<div key={format}>
    <dt>{format} 导出</dt><dd className="mono">{manifest.id} · {manifest.count} 条<br />{manifest.digest}</dd></div>)
  const reasons: ReactNode[] = []
  for (const [key, amount] of Object.entries(dataset?.reasons ?? {})) reasons.push(<span className="tag" key={key}>{key} · {amount}</span>)
  return <>
    {train && <form className="panel import-form" onSubmit={create}>
      <label className="field">样本来源<select name="source" value={source} onChange={switchSource} disabled={busy}>{data.demo_enabled && <option value="synthetic">本店合成对话</option>}<option value="p02">对话数据工坊 · 已批准版本 · {data.product_id}</option></select></label>
      {source === 'p02' && <label className="field">批准格式<select name="format"><option value="sharegpt">ShareGPT</option><option value="openai">OpenAI</option></select></label>}
      <label className="field">快照名称<input name="name" placeholder="输入可辨识的数据集名称" required maxLength={80} /></label>
      <button className="primary" disabled={busy}><Database />{busy ? '正在创建…' : '创建快照'}</button>
    </form>}
    {dataset ? <>
      <div className="between"><div className="actions"><select aria-label="选择数据集" value={dataset.id} onChange={choose}>{dataOptions(data.datasets)}</select>
        <small>{dataset.source === 'synthetic' ? '合成数据' : '已批准导出'} · {when(dataset.created_at)}</small></div>
        {train && (data.demo_enabled || dataset.source === 'p02') && <button onClick={start}>用于训练<ArrowRight /></button>}</div>
      <div className="stats">
        <div className="stat"><Database /><span>有效样本</span><strong>{dataset.total}</strong><small>共 {dataset.groups} 个拆分组</small></div>
        <div className="stat"><Files /><span>多轮样本</span><strong>{dataset.sft}</strong><small>含验证与盲测分区</small></div>
        <div className="stat"><Blocks /><span>偏好对</span><strong>{dataset.dpo}</strong><small>同问题、不同回答</small></div>
        <div className="stat"><ShieldAlert /><span>校验拦截</span><strong>{dataset.blocked}</strong><small>另去重 {dataset.duplicates} 条</small></div>
      </div>
      <section className="panel stack"><div className="panel-head"><h2>分区与追溯</h2>
        <div className="legend"><span>输入 {dataset.total + dataset.duplicates + dataset.blocked}</span><span>训练 {dataset.train}</span><span>验证 {dataset.validation}</span><span>盲测 {dataset.blind}</span></div></div>
        {reasons.length > 0 && <div className="row">{reasons}</div>}
        <details><summary>快照指纹与来源</summary><dl className="kv"><dt>快照 ID</dt><dd className="mono">{dataset.id}</dd>
          <dt>内容摘要</dt><dd className="mono">{dataset.digest}</dd><dt>来源</dt><dd className="mono">{dataset.sources.join(' · ')}</dd>{manifests}</dl></details>
        <div className="toolbar"><label className="search"><ListFilter /><input type="search" aria-label="搜索样本" value={search} onChange={query} placeholder="搜索问题、会话或来源" /></label>
          <select aria-label="样本分区" value={split} onChange={filter}><option value="">全部分区</option><option value="train">训练集</option><option value="validation">验证集</option><option value="blind">盲测集</option></select></div>
        <ReadState {...read} retry={refresh} />
        {read.data && (rows.length ? <div className="table-wrap sample-table"><table><thead><tr><th>分区</th><th>问题与编号</th><th>来源与会话</th><th className="num">轮次</th><th>偏好</th></tr></thead>
          <tbody>{rows}</tbody></table></div> : <div className="empty">无符合条件的样本</div>)}
      </section>
      <Recipes {...props} key={path} path={path} />
    </> : <div className="empty">暂无可用的数据快照</div>}
  </>
}
