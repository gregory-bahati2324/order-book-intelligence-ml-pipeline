/** Read-only label explorer endpoints (offline research data, not the live feed). */
import { get } from '@/services/api'
import type {
  Detail,
  FindKind,
  FindResult,
  ImpulseConfig,
  ImpulseEventDetail,
  ImpulseFindKind,
  ImpulsePreview,
  ImpulseSet,
  ImpulseTimeline,
  LabelSet,
  LabelSets,
  Timeline,
} from '@/types/labels'

const base = (s: LabelSet) => `/labels/${s.run_id}/${s.label_id}`
const ibase = (s: ImpulseSet) => `/labels/impulse/${s.run_id}/${s.label_id}`

export const labelsApi = {
  sets: (signal?: AbortSignal) => get<LabelSets>('/labels/sets', undefined, signal),
  timeline: (s: LabelSet, horizon: number, start: number, window: number, signal?: AbortSignal) =>
    get<Timeline>(`${base(s)}/timeline`, { horizon_ms: horizon, start_ms: start, window_ms: window, buckets: 240 }, signal),
  detail: (s: LabelSet, horizon: number, ts: number, context: number, signal?: AbortSignal) =>
    get<Detail>(`${base(s)}/detail`, { horizon_ms: horizon, ts_ms: ts, context_ms: context }, signal),
  find: (s: LabelSet, horizon: number, kind: FindKind, ts: number, direction: 'next' | 'prev') =>
    get<FindResult>(`${base(s)}/find`, { horizon_ms: horizon, kind, ts_ms: ts, direction }),
  // ---- impulse onset labels (method v2)
  impulseTimeline: (s: ImpulseSet, start: number, window: number, signal?: AbortSignal) =>
    get<ImpulseTimeline>(`${ibase(s)}/timeline`, { start_ms: start, window_ms: window, buckets: 240 }, signal),
  impulseEvent: (s: ImpulseSet, ts: number, context: number, signal?: AbortSignal) =>
    get<ImpulseEventDetail>(`${ibase(s)}/event`, { ts_ms: ts, context_ms: context }, signal),
  impulseFind: (s: ImpulseSet, kind: ImpulseFindKind, ts: number, direction: 'next' | 'prev') =>
    get<FindResult>(`${ibase(s)}/find`, { kind, ts_ms: ts, direction }),
  /** Detect movements with the given parameters on the stored price path; stores nothing. */
  impulsePreview: (s: ImpulseSet, start: number, window: number, overrides: Partial<ImpulseConfig>, signal?: AbortSignal) =>
    get<ImpulsePreview>(`/labels/impulse/${s.run_id}/preview`, { start_ms: start, window_ms: window, overrides: JSON.stringify(overrides) }, signal),
}
