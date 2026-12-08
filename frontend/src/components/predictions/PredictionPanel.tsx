import { FlaskConical } from 'lucide-react'
import { Panel } from '@/components/common/Panel'
import { ErrorNotice, Skeleton } from '@/components/common/Notice'
import type { AsyncState } from '@/hooks/useAsync'
import type { ModelsResponse } from '@/types/market'

export function PredictionPanel({ models }: { models: AsyncState<ModelsResponse> }) {
  const { data, error, loading, reload } = models
  return (
    <Panel title="Predictions (experimental)" actions={<FlaskConical size={14} className="text-dim" aria-hidden />}>
      <div className="space-y-3 p-3">
        <p className="rounded border border-line px-2.5 py-1.5 text-xs text-dim">
          Research output, not trading advice or a signal. Short-term price prediction is hard; any model must prove itself out of sample, after costs.
        </p>
        {loading && !data ? (
          <Skeleton lines={3} label="Loading models" />
        ) : error && !data ? (
          <ErrorNotice title="Could not load the model list" message={error.message} onRetry={reload} />
        ) : data && data.models.length === 0 ? (
          <div>
            <p className="text-[15px] font-semibold">No model is registered</p>
            <p className="mt-1 text-sm text-dim">
              Nothing is predicting right now. Predictions, their horizon, model version and historical performance will appear here once a model has been trained and registered.
            </p>
          </div>
        ) : (
          <ul className="m-0 list-none space-y-2 p-0">
            {data?.models.map((m) => (
              <li key={m.version} className="rounded border border-line-soft p-2.5">
                <p className="font-semibold">{m.version}{m.architecture ? <span className="ml-2 font-normal text-dim">{m.architecture}</span> : null}</p>
                {m.horizon_s != null && <p className="text-xs text-dim">Horizon {m.horizon_s}s</p>}
                {m.metrics && (
                  <dl className="m-0 mt-1 grid grid-cols-2 gap-x-3 text-sm">
                    {Object.entries(m.metrics).map(([k, v]) => (
                      <div key={k} className="flex justify-between"><dt className="text-dim">{k}</dt><dd className="m-0 num">{typeof v === 'number' ? v.toFixed(3) : String(v)}</dd></div>
                    ))}
                  </dl>
                )}
                <p className="mt-1 text-xs text-faint">Live predictions are not being served.</p>
              </li>
            ))}
          </ul>
        )}
      </div>
    </Panel>
  )
}
