import { useState, type ChangeEvent, type FormEvent, type ReactNode } from 'react'
import { CheckCheck, ClipboardCheck, FileBarChart, Scale } from 'lucide-react'
import { ReadState, useRead, when } from './LabFrame'
import { findItem, runOptions, stageNames, type Rating, type Run, type Tools } from './LabModel'

type Ballot = { id: string | null, question: string, variants: { id: string, answer: string }[], rubric: string[], remaining: number }
type Report = { ratings: Rating[], details: { sample_id: string, stage: string, reviewer: string, score: number, submitted: string }[] }

/** 展示匿名题卡。参数 props 含 Ballot 对象、提交回调与忙碌状态，返回三列评分表单，提交异常由工作区处理。 */
function Question({ ballot, post, busy }: { ballot: Ballot, post: Tools['post'], busy: boolean }) {
  const cards: ReactNode[] = []
  const instructions: ReactNode[] = []
  for (const text of ballot.rubric) instructions.push(<small key={text}>{text}</small>)
  for (const [position, option] of ballot.variants.entries()) {
    const label = '回答 ' + String.fromCharCode(65 + position)
    const scores: ReactNode[] = []
    for (let score = 1; score <= 5; score++) scores.push(<label key={score}>
      <input type="radio" name={option.id} value={score} aria-label={label + ' ' + score + ' 分'} required /><span>{score}</span>
    </label>)
    cards.push(<div className="variant" key={option.id}>
      <h3>{label}</h3><p>{option.answer}</p>
      <fieldset className="rating-options"><legend>独立评分</legend>{scores}</fieldset>
    </div>)
  }
  /** 仅提交匿名选项标识与分数。参数 event 为表单事件，无返回值，异常由工作区收集。 */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!ballot.id) return
    const values = new FormData(event.currentTarget)
    const scores: { id: string, score: number }[] = []
    // 保留服务器分配的匿名标识，不能用展示次序推断模型。
    for (const item of ballot.variants) scores.push({ id: item.id, score: Number(values.get(item.id)) })
    void post('/api/blind/' + ballot.id + '/score', { scores }, '评分已提交，已更新盲评报告。')
  }
  if (!ballot.id) return <div className="notice info"><CheckCheck size={18} /> 当前账号没有待评题目。</div>
  return <form key={ballot.id} className="stack" onSubmit={submit}>
    <section className="panel stack"><div className="between"><h2>{ballot.question}</h2><span className="badge info">含本题剩余 {ballot.remaining} 题</span></div>
      <div className="rubric"><Scale size={17} />{instructions}</div></section>
    <div className="compare-grid ballots">{cards}</div>
    <div className="form-actions"><small>三个回答顺序随机，提交后不可改分。</small>
      <button className="primary" disabled={busy}><ClipboardCheck />{busy ? '正在提交…' : '提交本题评分'}</button></div>
  </form>
}

/** 汇总真实评分并标明同题复核分母。参数 props 包含 Report 对象，返回统计、分歧及逐项记录，不抛异常。 */
function Summary({ report }: { report: Report }) {
  const stats: ReactNode[] = []
  const rows: ReactNode[] = []
  for (const stage of ['base', 'sft', 'dpo']) {
    for (const item of report.ratings) {
      if (item.stage !== stage) continue
      stats.push(<div className="inset stack" key={stage}><strong>{stageNames[stage]}</strong>
        <div className="score">{item.mean.toFixed(2)}<small> / 5</small></div>
        <div className="progress"><i style={{ width: item.mean * 20 + '%' }} /></div>
        <small>{item.reviewers} 人 · {item.samples} 题 · {item.ratings} 次评分</small>
        <span>{item.paired_samples ? '同题平均极差 ' + item.disagreement + ' 分 · ' + item.paired_samples + ' 题' : '暂无多人复核的题目'}</span>
      </div>)
    }
  }
  for (const [index, item] of report.details.entries()) rows.push(<tr key={index}><td className="mono">{item.sample_id}</td>
    <td>{stageNames[item.stage]}</td><td className="mono">{item.reviewer}</td><td className="num">{item.score}</td><td>{when(item.submitted)}</td></tr>)
  return <section className="panel stack">
    <div className="panel-head"><h2><FileBarChart />盲评报告</h2><small>仅统计已提交的人工评分</small></div>
    {stats.length ? <><div className="grid-3">{stats}</div><details><summary>查看评分明细</summary><div className="table-wrap">
      <table><thead><tr><th>样本</th><th>阶段</th><th>匿名评审</th><th className="num">评分</th><th>提交时间</th></tr></thead><tbody>{rows}</tbody></table>
    </div></details></> : <div className="empty">尚无已提交的评分</div>}
  </section>
}

/** 选择 DPO 训练链并按角色获取题卡。参数 props 为 Tools 对象，返回盲评与汇总界面，不抛异常。 */
export function BlindReview({ data, runId, chooseRun, review, version, refresh, post, busy }: Tools) {
  const runs: Run[] = []
  for (const run of data.runs) if (run.stage === 'dpo' && run.status === 'succeeded') runs.push(run)
  const current = findItem(runs, runId) ?? runs[0]
  const ballot = useRead<Ballot>(current && review ? '/api/blind?run_id=' + encodeURIComponent(current.id) : '', version)
  const report = useRead<Report>(current ? '/api/blind/' + encodeURIComponent(current.id) + '/report' : '', version)
  /** 切换盲评训练链。参数 event 为选择框变更事件，无返回值，不抛异常。 */
  function change(event: ChangeEvent<HTMLSelectElement>) { chooseRun(event.target.value) }
  if (!current) return <div className="panel empty">完成 DPO 实验后即可领取三版匿名题卡。</div>
  return <>
    <div className="between"><div className="actions"><label htmlFor="blind-run">对齐实验</label>
      <select disabled={busy} id="blind-run" value={current.id} onChange={change}>{runOptions(runs)}</select></div>
      <small>基础模型、SFT 与 DPO 使用同一问题及事实。</small></div>
    {!review && <div className="notice info">当前账号可查看报告。评分由审核员或管理员提交。</div>}
    <ReadState {...ballot} retry={refresh} />
    {ballot.data && <Question key={ballot.data.id} ballot={ballot.data} post={post} busy={busy} />}
    <ReadState {...report} retry={refresh} />
    {report.data && <Summary report={report.data} />}
  </>
}
