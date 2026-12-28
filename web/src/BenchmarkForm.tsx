import { useState, type ChangeEvent, type FormEvent } from 'react'
import { Play, Copy } from 'lucide-react'
import { explain } from './LabFrame'
import type { Ranking, Tools } from './LabModel'

type Document = { id: string, text: string }
type Question = { question: string, expected: string[] }

/** 拆分从表格复制的两列。参数 text 为输入文本、label 为字段名称，返回字符串对数组，格式不符抛 Error。 */
function pairs(text: string, label: string) {
  const rows: [string, string][] = []
  for (const [i, line] of text.split('\n').entries()) {
    if (!line.trim()) continue
    const parts = line.split(line.includes('\t') ? '\t' : '|')
    if (parts.length !== 2 || !parts[0].trim() || !parts[1].trim()) throw new Error(label + '第 ' + (i + 1) + ' 行需包含两列。')
    rows.push([parts[0].trim(), parts[1].trim()])
  }
  return rows
}

/** 核验文档编号和多标签引用。参数 docs 和 labels 为原始两列文本，返回业务请求字段，错误抛 Error。 */
function dataset(docs: string, labels: string) {
  const documents: Document[] = []
  const questions: Question[] = []
  const indexed = new Set<string>()
  const asked = new Set<string>()
  for (const [id, text] of pairs(docs, '文档')) {
    if (!/^[A-Za-z0-9_-]{1,64}$/.test(id)) throw new Error('文档编号须为 1 至 64 位字母、数字、短横线或下划线。')
    if (text.length > 1000) throw new Error('文档 ' + id + ' 超过 1000 个字符。')
    if (indexed.has(id)) throw new Error('存在重复文档编号 ' + id)
    indexed.add(id)
    documents.push({ id, text })
  }
  if (documents.length < 20 || documents.length > 100) throw new Error('文档数需在 20 至 100 篇之间，当前 ' + documents.length + ' 篇。')
  for (const [question, references] of pairs(labels, '问题')) {
    if (asked.has(question) || question.length > 500) throw new Error('请检查重复问题或超过 500 字符的问题。')
    asked.add(question)
    const expected: string[] = []
    for (const id of references.split(/[,，]/)) {
      const key = id.trim()
      // 丢弃无效引用会把错误标注计为精排失败，必须阻止整个批次提交。
      if (!indexed.has(key) || expected.includes(key)) throw new Error('第 ' + asked.size + ' 个问题含未知或重复的文档编号。')
      expected.push(key)
    }
    questions.push({ question, expected })
  }
  if (!questions.length || questions.length > 100) throw new Error('请提交 1 至 100 个问题及相关文档。')
  return { documents, questions }
}

/** 接收本店自有知识与标注，支持从既有快照复跑。参数 props 含 Tools、快照及按编号回读的回调，返回精排表单，异常在页内提示。 */
export function BenchmarkForm({ data, post, busy, study, show }: Tools & { study?: Ranking, show: (id: string) => void }) {
  const [source, setSource] = useState(data.demo_enabled ? 'synthetic' : 'custom')
  const [docs, setDocs] = useState('')
  const [labels, setLabels] = useState('')
  const [error, setError] = useState('')
  /** 修改实验来源。参数 event 为下拉框事件，无返回值，不抛异常。 */
  function changeSource(event: ChangeEvent<HTMLSelectElement>) { setSource(event.target.value); setError('') }
  /** 编辑知识清单。参数 event 为文本域事件，无返回值，不抛异常。 */
  function editDocs(event: ChangeEvent<HTMLTextAreaElement>) { setDocs(event.target.value); setError('') }
  /** 编辑问题标签。参数 event 为文本域事件，无返回值，不抛异常。 */
  function editLabels(event: ChangeEvent<HTMLTextAreaElement>) { setLabels(event.target.value); setError('') }
  /** 将本人可读取的自有实验拷回编辑框。无参数、无返回值，不抛异常。 */
  function reuse() {
    if (!study || study.source !== 'custom') return
    const articles: string[] = []
    const questions: string[] = []
    for (const [id, text] of Object.entries(study.documents)) articles.push(id + '\t' + text)
    for (const row of study.details) questions.push(row.question + '\t' + row.expected.join(','))
    setDocs(articles.join('\n'))
    setLabels(questions.join('\n'))
    setSource('custom')
    setError('')
  }
  /** 只提交用户选择的来源与引擎。参数 event 为表单提交事件，返回 Promise<void>，输入错误留在原表单。 */
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const mode = new FormData(event.currentTarget).get('mode')
    setError('')
    try {
      const body = source === 'custom' ? { mode, ...dataset(docs, labels) } : { mode }
      const result = await post<Ranking>('/api/ranking', body)
      if (result) show(result.id)
    } catch (reason) { setError(explain(reason)) }
  }
  return <form className="stack benchmark-form" onSubmit={submit}>
    <div className="toolbar"><label className="field">评测语料<select value={source} onChange={changeSource} disabled={busy}>
      <option value="custom">自有知识与标注</option>{data.demo_enabled && <option value="synthetic">内置合成样本</option>}</select></label>
      <label className="field">精排模式<select name="mode" disabled={busy}><option value="cpu">本地 CPU</option><option value="tei">已配置的 TEI 服务</option></select></label>
      {study?.source === 'custom' && <button type="button" disabled={busy} onClick={reuse}><Copy />载入本次语料</button>}
      <button className="primary" disabled={busy}><Play />{busy ? '正在对照…' : '运行精排对照'}</button></div>
    {source === 'custom' && <div className="grid-2">
      <label className="field">文档清单<textarea value={docs} onChange={editDocs} required disabled={busy} rows={7} placeholder="编号 | 脱敏知识正文" />
        <small>每行一篇，共 20 至 100 篇。可直接粘贴表格的两列。</small></label>
      <label className="field">问题与相关文档<textarea value={labels} onChange={editLabels} required disabled={busy} rows={7} placeholder="问题 | 相关编号，相关编号" />
        <small>每行一题，最多 100 题。多项相关编号用逗号分隔。</small></label>
    </div>}
    {error && <div className="notice danger" role="alert">{error}</div>}
  </form>
}
