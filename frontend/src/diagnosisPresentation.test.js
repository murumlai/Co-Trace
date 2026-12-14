import assert from 'node:assert/strict'
import test from 'node:test'
import {
  ADVISORY_BANNER_TEXT,
  assessEvidence,
  buildProvenanceSummary,
  modelConfidenceLabel,
} from './diagnosisPresentation.js'

test('missing metadata never produces a grounded evidence label', () => {
  const assessment = assessEvidence({})

  assert.equal(assessment.grounded, false)
  assert.match(assessment.reasons.join(' '), /metadata is unavailable/)
  assert.equal(assessment.contextLabel, 'Context source unavailable')
})

test('redacted log context with no known limitations is grounded', () => {
  const assessment = assessEvidence({
    analysis_source: 'llm',
    analysis_context_source: 'debug_excerpt',
    knowledge_match_status: 'matched',
    debuglog_status: 'excerpt',
  })

  assert.equal(assessment.grounded, true)
  assert.deepEqual(assessment.reasons, [])
  assert.equal(assessment.sourceLabel, 'Copilot hypothesis')
})

test('error-only, offline, missing-log, and unmatched-knowledge limitations are explicit', () => {
  const assessment = assessEvidence({
    analysis_source: 'stub',
    analysis_context_source: 'error_message',
    knowledge_match_status: 'no_match',
    debuglog_status: 'not_found',
    debuglog_message: 'DebugLog not found',
  })

  assert.equal(assessment.grounded, false)
  assert.deepEqual(assessment.reasons, [
    'Only the error message was available',
    'Offline placeholder, not a live diagnosis',
    'No matching product knowledge',
    'DebugLog not found',
  ])
  assert.equal(assessment.sourceLabel, 'Offline placeholder')
})

test('confidence is explicitly model-reported', () => {
  assert.equal(modelConfidenceLabel(0.824), '82% model-reported confidence')
  assert.equal(modelConfidenceLabel(null), null)
})

test('reused diagnosis separates current evidence from consumed provenance', () => {
  const assessment = assessEvidence({
    analysis_source: 'cached',
    analysis_context_source: 'debug_excerpt',
    evidence_consumed: false,
    debuglog_status: 'excerpt',
  })

  assert.equal(assessment.grounded, false)
  assert.equal(assessment.sourceLabel, 'Reused in batch')
  assert.ok(assessment.reasons.includes('Current source references were not consumed by this reused diagnosis'))
})

test('advisory banner text explicitly requires human verification', () => {
  assert.equal(ADVISORY_BANNER_TEXT, 'Advisory — verify before manufacturing action')
})

test('provenance summary surfaces AI model and matched knowledge doc IDs', () => {
  const summary = buildProvenanceSummary({
    analysis_source: 'llm',
    analysis_model: 'claude-sonnet-5.5',
    knowledge_doc_ids: ['doc-a', 'doc-b', 'doc-a'],
  })

  assert.equal(summary.originKind, 'llm')
  assert.equal(summary.badgeLabel, 'AI model: claude-sonnet-5.5')
  assert.equal(summary.tone, 'accent')
  assert.deepEqual(summary.knowledgeDocIds, ['doc-a', 'doc-b'])
  assert.equal(summary.cacheOrigin, null)
})

test('provenance summary surfaces reviewed playbook ID and approver', () => {
  const summary = buildProvenanceSummary({
    analysis_source: 'playbook',
    playbook_id: 'pb-99',
    playbook_approved_by: 'checker_bob',
  })

  assert.equal(summary.originKind, 'playbook')
  assert.equal(summary.badgeLabel, 'Reviewed playbook pb-99 · approved by checker_bob')
  assert.equal(summary.tone, 'pass')
  assert.equal(summary.playbookId, 'pb-99')
  assert.equal(summary.playbookApprovedBy, 'checker_bob')
})

test('provenance summary surfaces disk-cache and batch-cache origins with fallback doc IDs', () => {
  const diskCache = buildProvenanceSummary({
    analysis_source: 'local-cache',
    analysis_cache_key: 'abcdef1234567890',
    analysis_model: 'claude-sonnet-5.5',
    knowledge_section_ids: ['docX-s000', 'docX-s001', 'docY-s000'],
  })

  assert.equal(diskCache.cacheOrigin, 'Saved analysis cache (abcdef12)')
  assert.equal(diskCache.badgeLabel, 'Saved analysis cache (abcdef12) · claude-sonnet-5.5')
  assert.deepEqual(diskCache.knowledgeDocIds, ['docX', 'docY'])

  const batchCache = buildProvenanceSummary({
    analysis_source: 'cached',
    analysis_origin_unit_id: 'unit-001',
  })

  assert.equal(batchCache.cacheOrigin, 'Batch cache reuse (from unit-001)')
  assert.equal(batchCache.badgeLabel, 'Batch cache reuse (from unit-001)')
})

