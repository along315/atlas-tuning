import { useState, type ChangeEvent, type FormEvent, type ReactNode } from 'react'
import { ArrowRight, Check, GitCompareArrows, Search } from 'lucide-react'
import { percent, ReadState, useRead, when } from './LabFrame'
import { BenchmarkForm } from './BenchmarkForm'
import type { Ranking, Tools } from './LabModel'

/** 标示命中标签并给出文档内容。参数 ids 和 expected 为文档编号数组、docs 为正文字典，返回行内标签数组，不抛异常。 */
function documents(ids: string[], expected: string[], docs: Record<string, string>) {
  const items: ReactNode[] = []
  for (const id of ids) items.push(<span key={id} className={'badge ' + (expected.includes(id) ? 'success' : 'neutral')} title={docs[id]}>
    {expected.includes(id) && <Check size={12} />}{id}</span>)
  return items
}

/** 呈现最近精排快照及逐题候选。参数 props 为 Tools，包含后端数据与权限回调，返回精排工作区，不抛异常。 */
export function RankingStudy(props: Tools) {
  const { data, version, train, busy } = props
  const [query, setQuery] = useState('')
  const [change, setChange] = useState('')
  const [studyId, setStudyId] = useState('')
  const [ticket, setTicket] = useState(0)
  const [lookup, setLookup] = useState('')
  const read = useRead<Ranking>(studyId ? '/api/ranking/' + encodeURIComponent(studyId) : '', version + ticket)
  const study = studyId ? read.data : data.ranking
  /** 成功提交后按返回编号回读，防止并发实验覆盖本次结果。参数 id 为编号字符串，无返回值，不抛异常。 */
  function show(id: string) { setLookup(id); setStudyId(id); setTicket(ticket + 1); setQuery(''); setChange('') }
  /** 编辑关键词。参数 event 为输入变更事件，无返回值，不抛异常。 */
  function search(event: ChangeEvent<HTMLInputElement>) { setQuery(event.target.value) }
  /** 选择命中变化。参数 event 为下拉框变更事件，无返回值，不抛异常。 */
  function filter(event: ChangeEvent<HTMLSelectElement>) { setChange(event.target.value) }
  /** 编辑实验编号。参数 event 为输入框变更事件，无返回值，不抛异常。 */
  function edit(event: ChangeEvent<HTMLInputElement>) { setLookup(event.target.value) }
  /** 读取历史实验或清空编号回到最新。参数 event 为表单提交事件，无返回值，不抛异常。 */
  function find(event: FormEvent<HTMLFormElement>) { event.preventDefault(); show(lookup.trim()) }
  /** 仅重试当前历史编号。无参数，无返回值，不抛异常。 */
  function retry() { setTicket(ticket + 1) }
  const rows: ReactNode[] = []
  for (const row of study?.details ?? []) {
    if (!study || !row.question.includes(query.trim())) continue
    const before = row.before.filter(contains)
    const after = row.after.filter(contains)
    /** 查验文档是否在当前题目的标注集中。参数 id 为文档编号字符串，返回布尔值，不抛异常。 */
    function contains(id: string) { return row.expected.includes(id) }
    // 即使仍命中另一篇文档，丢失已命中的任一标签也属于退化。
    const lost: string[] = []
    for (const id of before) if (!after.includes(id)) lost.push(id)
    const state = lost.length ? '退化' : after.length > before.length ? '改善' : after.length ? '均命中' : '均未命中'
    if (change && state !== change) continue
    const candidates: ReactNode[] = []
    for (const [index, id] of row.recalled.entries()) candidates.push(<tr key={id}>
      <td>{index + 1}</td><td>{documents([id], row.expected, study.documents)}</td><td className="wrap">{study.documents[id]}</td>
      <td className="num">{row.similarities[index].toFixed(4)}</td><td className="num">{row.scores[index].toFixed(4)}</td>
      <td className="num">{row.after.includes(id) ? row.after.indexOf(id) + 1 : '—'}</td></tr>)
    rows.push(<article key={row.question} className="rank-question">
      <div className="between"><h3>{row.question}</h3><span className={'badge ' + (state === '改善' ? 'success' : state === '退化' ? 'danger' : 'neutral')}>{state}</span></div>
      <div className="row"><small>相关标注</small>{documents(row.expected, row.expected, study.documents)}
        <small>原排 {row.baseline_ms.toFixed(3)} ms · 含精排 {row.reranked_ms.toFixed(3)} ms</small></div>
      <div className="rank-pair"><div className="actions"><small>原排</small>{documents(row.before, row.expected, study.documents)}</div>
        <ArrowRight size={16} /><div className="actions"><small>精排</small>{documents(row.after, row.expected, study.documents)}</div></div>
      {lost.length > 0 && <small className="error">精排丢失相关文档 {lost.join('、')}</small>}
      {row.selected && <div className="actions"><small>最终选用</small>{documents(row.selected, row.expected, study.documents)}</div>}
      <details><summary>查看 {row.recalled.length} 条召回候选</summary><div className="table-wrap"><table>
        <thead><tr><th>原排</th><th>编号</th><th>候选内容</th><th className="num">相似度</th><th className="num">精排分</th><th className="num">入选位次</th></tr></thead>
        <tbody>{candidates}</tbody></table></div></details>
    </article>)
  }
  return <>
    <section className="panel stack">
      <div className="panel-head"><h2><GitCompareArrows />同一知识快照对照</h2>
        <small>{data.product_id}</small></div>
      {train && <BenchmarkForm {...props} study={study ?? undefined} show={show} />}
      <form className="toolbar" onSubmit={find}><label className="search"><Search /><input aria-label="精排实验编号" value={lookup} onChange={edit} placeholder="按实验编号回看，留空查看最新" maxLength={64} pattern="[A-Za-z0-9_\-]+" /></label>
        <button disabled={busy}>读取实验</button></form>
      <ReadState {...read} retry={retry} />
      {study ? <>
        <div className="between"><span className="mono">实验 {study.id}</span><small>{when(study.created_at)} · {study.mode.toUpperCase()} · {study.queries} 个问题</small></div>
        <div className="between"><span className="badge neutral">{study.source === 'custom' ? '自有语料' : study.source === 'synthetic' ? '合成样本' : '来源未记录'}</span>
          <span>命中率变化 {Number(((study.reranked.hit_rate - study.baseline.hit_rate) * 100).toFixed(2))} 个百分点</span></div>
        {study.decision ? <div className={'notice between ' + (study.decision.accepted ? 'success' : 'warning')}>
          <span>{study.decision.reason} · 退化 {study.decision.regressions} 题</span>
          <strong>选用{study.decision.selected === 'baseline' ? '原始排序' : '联合精排'}</strong></div> :
          <div className="notice warning">此历史快照没有精排选择记录。</div>}
        <div className="compare-grid">
          <ScoreCard label="原始排序" model={study.encoder} score={study.baseline} k={study.k} />
          <ScoreCard label="联合精排" model={study.reranker} score={study.reranked} k={study.k} />
        </div>
        <p className="help">两组均从相同的 Top {study.recall_k} 候选中取前 {study.k} 条。命中率按至少命中一条标注的问题占比计算，召回率按找回的标注数占比计算。</p>
        <details><summary>快照与召回参数</summary><dl className="kv"><dt>快照摘要</dt><dd className="mono">{study.snapshot}</dd>
          <dt>向量空间</dt><dd>{study.dimension} 维 · {study.metric}</dd><dt>建索引耗时</dt><dd>{study.index_ms.toFixed(3)} ms</dd>
          <dt>候选召回率</dt><dd>{percent(study.retrieval.recall)} @ {study.recall_k}</dd></dl></details>
      </> : !studyId && <div className="empty">暂无实验记录</div>}
    </section>
    {study && <section className="panel"><div className="panel-head"><h2>逐题证据 <small>{rows.length} 条</small></h2>
      <div className="toolbar"><label className="search"><Search /><input type="search" aria-label="搜索精排问题" placeholder="搜索问题" value={query} onChange={search} /></label>
        <select aria-label="命中变化" value={change} onChange={filter}><option value="">全部变化</option><option>改善</option><option>退化</option><option>均命中</option><option>均未命中</option></select></div></div>
      {rows.length ? rows : <div className="empty">没有满足筛选条件的问题</div>}</section>}
  </>
}

/** 表示同一 K 下的一组指标。参数 props 含标题、模型字符串、得分结构和数字 k，返回指标卡片，不抛异常。 */
function ScoreCard({ label, model, score, k }: { label: string, model: string, score: Ranking['baseline'], k: number }) {
  return <div className="inset stack">
    <div className="between"><strong>{label} · Top {k}</strong><small>{model}</small></div>
    <div className="between"><strong className="score">{percent(score.hit_rate)}</strong><span>命中 {score.hits} / {score.total} 题</span></div>
    <div className="progress"><i style={{ width: percent(score.hit_rate) }} /></div>
    <div className="between"><small>召回率 {percent(score.recall)}</small><small>平均耗时 {score.latency_ms.toFixed(3)} ms</small></div>
  </div>
}
