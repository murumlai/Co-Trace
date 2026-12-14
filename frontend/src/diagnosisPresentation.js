export const ADVISORY_BANNER_TEXT = 'Advisory — verify before manufacturing action'

export const ANALYSIS_SOURCE_LABEL = {
  llm: 'Copilot hypothesis',
  stub: 'Offline placeholder',
  cached: 'Reused in batch',
  'local-cache': 'Saved hypothesis',
  playbook: 'Reviewed playbook',
}

export const CONTEXT_SOURCE_LABEL = {
  debug_excerpt: 'DebugLog excerpt',
  ftrunner_snippet: 'FTRunner snippet',
  error_message: 'Error message only',
}

function uniqueStrings(values) {
  const seen = new Set()
  const out = []
  for (const raw of values) {
    const val = typeof raw === 'string' ? raw.trim() : ''
    if (!val || seen.has(val)) continue
    seen.add(val)
    out.push(val)
  }
  return out
}

function extractKnowledgeDocIds(attempt = {}) {
  if (Array.isArray(attempt.knowledge_doc_ids) && attempt.knowledge_doc_ids.length > 0) {
    return uniqueStrings(attempt.knowledge_doc_ids)
  }
  const fromSections = Array.isArray(attempt.knowledge_section_ids)
    ? attempt.knowledge_section_ids.map((id) => {
        const text = typeof id === 'string' ? id.trim() : ''
        if (!text) return ''
        const idx = text.lastIndexOf('-s')
        return idx > 0 ? text.slice(0, idx) : text
      })
    : []
  const fromRefs = Array.isArray(attempt.evidence_references)
    ? attempt.evidence_references
        .filter((ref) => ref && ref.kind === 'knowledge_section')
        .map((ref) => {
          if (ref.doc_id) return ref.doc_id
          const sid = typeof ref.section_id === 'string' ? ref.section_id.trim() : ''
          const idx = sid.lastIndexOf('-s')
          return idx > 0 ? sid.slice(0, idx) : sid
        })
    : []
  return uniqueStrings([...fromSections, ...fromRefs])
}

export function buildProvenanceSummary(attempt = {}) {
  const source = attempt.analysis_source || 'pending'
  const model = typeof attempt.analysis_model === 'string' && attempt.analysis_model.trim()
    ? attempt.analysis_model.trim()
    : null
  const playbookId = typeof attempt.playbook_id === 'string' && attempt.playbook_id.trim()
    ? attempt.playbook_id.trim()
    : null
  const playbookApprovedBy = typeof attempt.playbook_approved_by === 'string' && attempt.playbook_approved_by.trim()
    ? attempt.playbook_approved_by.trim()
    : null
  const cacheKey = typeof attempt.analysis_cache_key === 'string' && attempt.analysis_cache_key.trim()
    ? attempt.analysis_cache_key.trim()
    : null
  const originUnit = typeof attempt.analysis_origin_unit_id === 'string' && attempt.analysis_origin_unit_id.trim()
    ? attempt.analysis_origin_unit_id.trim()
    : null
  const knowledgeDocIds = extractKnowledgeDocIds(attempt)

  let badgeLabel = 'Pending provenance'
  let tone = 'muted'
  let cacheOrigin = null

  if (source === 'playbook') {
    const idLabel = playbookId || 'reviewed'
    badgeLabel = playbookApprovedBy
      ? `Reviewed playbook ${idLabel} · approved by ${playbookApprovedBy}`
      : `Reviewed playbook ${idLabel}`
    tone = 'pass'
  } else if (source === 'llm') {
    badgeLabel = model ? `AI model: ${model}` : 'AI model: Enterprise Copilot'
    tone = 'accent'
  } else if (source === 'local-cache') {
    const shortKey = cacheKey ? cacheKey.slice(0, 8) : null
    cacheOrigin = shortKey ? `Saved analysis cache (${shortKey})` : 'Saved analysis cache'
    badgeLabel = model ? `${cacheOrigin} · ${model}` : cacheOrigin
    tone = 'muted'
  } else if (source === 'cached') {
    cacheOrigin = originUnit ? `Batch cache reuse (from ${originUnit})` : 'Batch cache reuse'
    badgeLabel = model ? `${cacheOrigin} · ${model}` : cacheOrigin
    tone = 'muted'
  } else if (source === 'stub') {
    badgeLabel = 'Offline heuristic stub (no live AI)'
    tone = 'warn'
  }

  const details = []
  if (model) details.push({ label: 'AI model', value: model })
  if (playbookId) {
    details.push({
      label: 'Playbook',
      value: playbookApprovedBy ? `${playbookId} (approved by ${playbookApprovedBy})` : playbookId,
    })
  }
  if (knowledgeDocIds.length > 0) {
    details.push({ label: 'Knowledge docs', value: knowledgeDocIds.join(', ') })
  }
  if (cacheOrigin) {
    details.push({ label: 'Cache origin', value: cacheOrigin })
  }

  return {
    originKind: source,
    badgeLabel,
    tone,
    model,
    playbookId,
    playbookApprovedBy,
    knowledgeDocIds,
    cacheOrigin,
    details,
  }
}

export function assessEvidence(attempt = {}) {
  const reasons = []
  const contextSource = attempt.analysis_context_source
  if (attempt.evidence_consumed === false) {
    reasons.push('Current source references were not consumed by this reused diagnosis')
  }
  if (!contextSource) reasons.push('Analysis context metadata is unavailable')
  if (contextSource === 'error_message') reasons.push('Only the error message was available')
  if (attempt.analysis_source === 'stub') reasons.push('Offline placeholder, not a live diagnosis')
  if (attempt.knowledge_match_status && attempt.knowledge_match_status !== 'matched') {
    reasons.push('No matching product knowledge')
  }
  if (
    attempt.debuglog_status &&
    !['excerpt', 'not_applicable'].includes(attempt.debuglog_status)
  ) {
    reasons.push(attempt.debuglog_message || 'DebugLog evidence was unavailable')
  }
  const hasLogContext = ['debug_excerpt', 'ftrunner_snippet'].includes(contextSource) && attempt.evidence_consumed !== false
  return {
    grounded: hasLogContext && reasons.length === 0,
    reasons,
    sourceLabel: ANALYSIS_SOURCE_LABEL[attempt.analysis_source] || attempt.analysis_source || 'Pending analysis',
    contextLabel: CONTEXT_SOURCE_LABEL[contextSource] || 'Context source unavailable',
  }
}

export function modelConfidenceLabel(confidence) {
  return confidence == null ? null : `${Math.round(Number(confidence) * 100)}% model-reported confidence`
}
