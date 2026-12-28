import { useRef, useState } from 'react'
import { Database, FlaskConical, GitBranch, ListOrdered, Scale, X } from 'lucide-react'
import { api, type User } from './api'
import { explain, LabFrame, ReadState, useRead, type Page } from './LabFrame'
import { type Overview, type Tools, type Evaluation } from './LabModel'
import { Training } from './Training'
import { Datasets } from './Datasets'
import { RankingStudy } from './Ranking'
import { BlindReview } from './BlindReview'
import { Releases } from './Releases'
import './atlas.css'
import './product.css'

const pages: Page[] = [
  { name: '训练实验', icon: FlaskConical, description: '选择 CPU 风格对照或本地 LLaMA-Factory 队列，核对两阶段训练结果与产物。' },
  { name: '数据准备', icon: Database, description: '核对批准来源与敏感扫描结果，按会话和近重复组隔离训练、验证与盲测数据。' },
  { name: '知识精排', icon: ListOrdered, description: '使用相同的问题、知识快照和最终条数，比较精排前后的命中与耗时。' },
  { name: '匿名盲评', icon: Scale, description: '用同一套五分量表分别评价三个匿名回答，查阅独立评分与分歧。' },
  { name: '版本发布', icon: GitBranch, description: '核对当前店铺的模型产物，验证事实更新，并管理文本与语音通道的共享版本。' },
]
const views = [Training, Datasets, RankingStudy, BlindReview, Releases]

/** 识别评测登记回执。参数 value 为未知接口返回值，返回类型保护布尔值，不抛异常。 */
function isReceipt(value: unknown): value is Evaluation {
  return Boolean(value && typeof value === 'object' && 'case_id' in value && typeof value.case_id === 'string'
    && 'status' in value && value.status === 'submitted' && 'comparison' in value && Array.isArray(value.comparison))
}

/**
 * 维护训练工作区会话、角色边界、实验选择与写入回读。
 * @param props 带有已验证 User 身份的对象。
 * @returns 模型训练与对齐产品的 React 节点。
 * @throws 无，读取和写入异常转换为可恢复的状态。
 */
export default function Product({ user }: { user: User }) {
  const [index, setIndex] = useState(0)
  const [version, setVersion] = useState(0)
  const [runId, chooseRun] = useState('')
  const [datasetId, chooseDataset] = useState('')
  const [notice, setNotice] = useState<{ message: string, error?: boolean }>()
  const [busy, setBusy] = useState(false)
  const [proof, setProof] = useState<Tools['proof']>()
  const lock = useRef(false)
  const train = ['admin', 'operator'].includes(user.role)
  const review = ['admin', 'reviewer'].includes(user.role)
  const allowed = train || review
  const overview = useRead<Overview>(allowed ? '/api/overview' : '', version)
  const View = views[index]

  /** 隐藏当前消息。无参数，无返回值，不抛异常。 */
  function dismiss() { setNotice(undefined) }
  /** 获取新快照并废弃旧的并发前提。无参数，无返回值，不抛异常。 */
  function refresh() { if (!lock.current) { dismiss(); setVersion(version + 1) } }
  /** 按序号进入业务页。参数 next 为数字索引，无返回值，不抛异常。 */
  function go(next: number) {
    if (lock.current) return
    dismiss()
    // 精排、审批和其他评审的写入均可能发生在离开页面期间，跨页重新读取快照。
    if (next !== index) setVersion(version + 1)
    setIndex(next)
    window.scrollTo(0, 0)
  }
  /** 响应侧栏选择。参数 next 为 Page 对象，无返回值，不抛异常。 */
  function select(next: Page) { go(pages.indexOf(next)) }

  /**
   * 串行提交操作，写入成功后再读取快照，预览类请求保留问题与输入。
   * @param path string，同源业务路径。
   * @param body object 或 undefined，请求参数。
   * @param message 可选成功提示字符串，有值时回读业务快照。
   * @returns Promise，成功携带泛型响应 T，失败或请求重复返回空值。
   * @throws 无，业务冲突和网络错误在原页显示。
   */
  async function post<T>(path: string, body: object | undefined, message?: string): Promise<T | undefined> {
    if (lock.current) return
    lock.current = true
    setBusy(true)
    dismiss()
    try {
      const result = await api<T>(path, { method: 'POST', body: JSON.stringify(body) })
      if (message) {
        let detail = message
        let failed = false
        if (result && typeof result === 'object') {
          if (isReceipt(result)) {
            const receipt = result
            setProof({ id: path.split('/')[3], receipt })
            failed = Boolean(receipt.diagnostic?.id && !receipt.diagnostic.passed)
            if (failed) detail = '评测服务已登记用例，三阶段事实或安全检查未通过。'
          }
          if ('status' in result && result.status === 'failed') { failed = true; detail = '训练未成功，请查看本次实验日志。' }
        }
        if (result && typeof result === 'object' && 'status' in result && result.status === 'queued') detail = '已排队，等待本地工作进程领取。'
        setNotice({ message: detail, error: failed })
        setVersion(version + 1)
        window.scrollTo(0, 0)
      }
      return result
    } catch (reason) {
      setNotice({ message: explain(reason), error: true })
    } finally {
      setBusy(false)
      lock.current = false
    }
  }
  const tools: Omit<Tools, 'data'> = { train, review, busy, version, post, refresh, proof, runId, chooseRun, datasetId, chooseDataset, go }
  const mode = overview.data?.demo_enabled ? '演练环境' : overview.data ? '本店工作区' : '正在读取'
  return <LabFrame user={user} page={pages[index]} pages={pages} select={select} refresh={refresh} mode={mode}>
    {!allowed && <div className="notice warning">当前账号无实验权限，请使用运营、审核或管理员账号。</div>}
    {notice && <div className={'notice between frame-flash ' + (notice.error ? 'danger' : 'success')} role={notice.error ? 'alert' : 'status'}>
      <span>{notice.message}</span>
      <button className="icon-btn" aria-label="关闭提示" onClick={dismiss}><X /></button></div>}
    <ReadState {...overview} retry={refresh} />
    {overview.data && <View {...tools} data={overview.data} />}
  </LabFrame>
}
