import { ApiError } from './api'
import { errorText } from './format'
import { t } from './i18n'
import { forgejoConfigError, runError } from './runMessages'

/** Translate stable API codes without interpreting provider or agent prose. */
export function reviewError(error: unknown): string {
  if (!(error instanceof ApiError)) return errorText(error)
  const forgejo = forgejoConfigError(error.code, error.message)
  if (forgejo) return forgejo
  switch (error.code) {
    case 'conflict': return t('review.apiConflict')
    case 'no_pr': return t('review.apiNoPr')
    case 'missing_note': return t('review.apiMissingNote')
    case 'pr_not_open': return t('review.apiNotOpen')
    case 'trace_db_locked':
    case 'base_mutation_pending':
    case 'base_recovery_required':
    case 'request_timeout':
    case 'task_busy':
    case 'already_running':
    case 'run_running': return runError(error)
    default: return t('review.apiFailure', { code: error.code })
  }
}
