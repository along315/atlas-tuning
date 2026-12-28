import type { ReactNode } from 'react'
import { when } from './LabFrame'

export type Dataset = {
  id: string, name: string, source: string, created_at: string, digest: string, total: number, train: number, validation: number,
  blind: number, sft: number, dpo: number, groups: number, duplicates: number, blocked: number, sources: string[], exports: Record<string, { id: string, digest: string, count: number }>, reasons?: Record<string, number>
}
export type Sample = { id: string, split: string, conversation: string, turns: number, preference: boolean, source: string, question: string, group?: string }
export type Recipe = { ready: boolean, config: object, commands: string[], resources: { estimated_vram_gib: number, disk_gib: number, assumptions: string } }
export type Backend = 'cpu' | 'llamafactory'
export type Run = {
  backend?: Backend, manifest?: Record<string, unknown>,
  id: string, dataset_id: string, digest: string, attempt: number, lease_until: number, stage: 'sft' | 'dpo', parent_id: string | null, model: string, status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled',
  epochs: number, created_at: string, loss: number | null, metrics: { epoch: number, loss: number, val_loss: number | null }[],
  logs: string[], error: string | null, artifact: string | null, safety_passed: boolean
}
export type Admission = { allowed: boolean, reasons: string[], study_id: string | null, strict: boolean }
export type Deployment = { study_id?: string | null, revision: number, run_id: string, model: string, previous_id: string | null, action: string, created_at: string | null, safety_passed: boolean, channels: string[] }
export type Rating = { run_id: string, stage: string, mean: number, reviewers: number, samples: number, ratings: number, disagreement: number, paired_samples: number }
type Score = { hits: number, total: number, hit_rate: number, recall: number, latency_ms: number }
export type Ranking = {
  source?: 'custom' | 'synthetic', product_id?: string,
  decision?: { accepted: boolean, reason: string, selected: 'baseline' | 'reranked', regressions: number },
  id: string, created_at: string, snapshot: string, encoder: string, reranker: string, queries: number, k: number, recall_k: number,
  baseline: Score, reranked: Score, retrieval: Score, mode: string, index_ms: number, dimension: number, metric: string,
  documents: Record<string, string>, details: { selected?: string[], question: string, expected: string[], before: string[], after: string[], recalled: string[], baseline_ms: number, reranked_ms: number, scores: number[], similarities: number[] }[]
}
export type Overview = {
  trainer?: { enabled: boolean, backend: 'llamafactory', reason: string }, demo_enabled: boolean, product_id: string,
  datasets: Dataset[], runs: Run[], deployment: Deployment, history: Deployment[], ranking: Ranking | null, ratings: Rating[], mode: string,
  config: { model: string, rank: number, alpha: number, learning_rate: number, quantization_bit: number, estimated_vram_gib: number,
    cloud: { model: string, rank: number, learning_rate: number, available: boolean, reason: string },
    cpu: { model: string, features: number, classes: number, learning_rate: number, beta: number } }
}
export type Evaluation = {
  case_id: string, status: string, comparison: { model: string, stage: string, answer: string }[],
  diagnostic?: { id?: string, passed: boolean, release_authorized: boolean, items: {
    stage: string, model: string, fact_retained: boolean, sensitive_output: boolean
  }[] }
}
export type Tools = {
  proof?: { id: string, receipt: Evaluation },
  data: Overview, train: boolean, review: boolean, version: number, busy: boolean, refresh: () => void,
  post: <T>(path: string, body: object | undefined, message?: string) => Promise<T | undefined>,
  datasetId: string, chooseDataset: (id: string) => void, runId: string, chooseRun: (id: string) => void,
  go: (index: number) => void
}
export const stageNames: Record<string, string> = { base: '基础模型', sft: '监督微调', dpo: '偏好对齐' }
export const runStates = { queued: '排队中', cancelled: '已取消', failed: '训练失败', succeeded: '已完成', running: '训练中' }

/** 格式化实验标识。参数 run 为 Run 对象，返回区分时间及编号的字符串，无异常。 */
export function title(run: Run) { return run.stage.toUpperCase() + (run.backend === 'llamafactory' ? ' · LLaMA-Factory' : ' · CPU') + ' · ' + when(run.created_at) + ' · ' + run.id.slice(0, 8) }

/** 找到指定编号。参数 items 为包含字符串编号的泛型数组、id 为字符串，返回匹配记录或空值，不抛异常。 */
export function findItem<T extends { id: string }>(items: T[], id: string) {
  for (const item of items) if (item.id === id) return item
}

/** 数据集选择器。参数 items 为 Dataset 数组，返回 React 选项数组，无异常。 */
export function dataOptions(items: Dataset[]) {
  const options: ReactNode[] = []
  for (const item of items) options.push(<option key={item.id} value={item.id}>{item.name} · {item.id.slice(0, 6)}</option>)
  return options
}

/** 实验选择器。参数 items 为 Run 数组，返回 React 选项数组，无异常。 */
export function runOptions(items: Run[]) {
  const options: ReactNode[] = []
  for (const item of items) options.push(<option key={item.id} value={item.id}>{title(item)}</option>)
  return options
}

/** 渲染安全结果。参数 props 含 passed 布尔判定，返回状态文本节点，无异常。 */
export function Safety({ passed }: { passed: boolean }) {
  return <span className={'badge ' + (passed ? 'success' : 'warning')}>{passed ? '安全校验通过' : '安全未通过'}</span>
}
