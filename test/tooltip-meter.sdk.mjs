export * from './tooltip-layout.sdk.mjs'
import { host, gatewayActivationEpoch } from './tooltip-layout.sdk.mjs'

// Supply the same scoped backend result as the session meter receives.
export const useQuery = ({ queryKey, enabled } = {}) => {
  const sessionId = host.state.focusedSessionId.get()
  const data = enabled && queryKey?.[1] === 'session-summary' && queryKey[3] === sessionId
    ? { identity: `${queryKey[2]}#${gatewayActivationEpoch()}`, sessionId, payload: {
        ok: true, session_id: sessionId, recorded_model: 'synthetic-model', recorded_provider: 'synthetic',
        population: { requested: 'all', satisfied: true },
        totals: { calls: 2, input_tokens: 1200, output_tokens: 300, cache_read_tokens: 4800,
          cache_write_tokens: 120, prompt_tokens: 6120, cache_read_state: 'reported', cache_write_state: 'reported' },
        valuation: { billing: ['included'], api_equivalent_usd: .123, api_equivalent_basis: 'exact',
          read_benefit_usd: .004, read_benefit_basis: 'billed', read_benefit_calls: 2, read_benefit_tokens: 4800 }
      } }
    : null
  return { isLoading: false, isFetching: false, data }
}
