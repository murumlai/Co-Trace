import { expect, test } from '@playwright/test'
import { installApiFixture, stakeholderView } from './apiFixture'

test('opens Home, reopens a batch, and navigates the real shell', async ({ page }) => {
  const pageErrors = []
  page.on('pageerror', (error) => pageErrors.push(error.message))
  const fixture = await installApiFixture(page)

  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Upload test logs' })).toBeVisible()
  await expect(page.getByText('Sign in with GitHub')).toHaveCount(0)

  await page.getByRole('button', { name: 'Recent batches' }).click()
  await expect(page.getByText('Batches in the shared workspace')).toBeVisible()
  await expect(page.getByText('0 attempts')).toBeVisible()
  await page.getByRole('button', { name: /Synthetic batch/ }).click()
  await expect(page.getByRole('heading', { name: 'Engineer view' })).toBeVisible()

  await page.getByRole('button', { name: 'Stakeholders', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Synthetic batch' })).toBeVisible()
  const downloadStarted = page.waitForEvent('download')
  await page.getByRole('button', { name: 'Export CSV' }).click()
  const download = await downloadStarted
  expect(download.suggestedFilename()).toMatch(/^co-trace_synthetic-job_all_.*\.csv$/)

  expect(fixture.unexpected).toEqual([])
  expect(pageErrors).toEqual([])
})

test('rejects requests that are absent from the fixture contract', async ({ page }) => {
  const fixture = await installApiFixture(page)
  await page.goto('/')

  const status = await page.evaluate(async () => {
    const response = await fetch('/api/not-in-the-fixture')
    return response.status
  })

  expect(status).toBe(599)
  expect(fixture.unexpected).toEqual(['GET /api/not-in-the-fixture'])
})

test('persists an acknowledged running job before polling completes', async ({ page }) => {
  let uploadCount = 0
  let statusCount = 0
  const fixture = await installApiFixture(page, new Map([
    ['POST /api/upload', async (route) => {
      uploadCount += 1
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ job_id: 'running-job' }) })
    }],
    ['GET /api/jobs/running-job/status', async (route) => {
      statusCount += 1
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(statusCount === 1 ? {
          status: 'running',
          progress: { stage: 'analysis', processed: 1, total: 2 },
          message: 'Analyzing',
        } : {
          status: 'done',
          progress: { stage: 'complete', processed: 2, total: 2 },
          message: 'Complete',
          warnings: [],
        }),
      })
    }],
  ]))
  await page.goto('/')

  await page.locator('input[type="file"]').nth(1).setInputFiles({
    name: 'ftrunnerlog01.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('fixture'),
  })
  await page.getByRole('button', { name: 'Process batch' }).click()
  await expect(page).toHaveURL(/job=running-job/)
  await page.reload()
  await expect.poll(() => statusCount).toBeGreaterThanOrEqual(2)

  expect(uploadCount).toBe(1)
  expect(fixture.unexpected).toEqual([])
})

test('reconstructs a large exact drill-down from its compact link', async ({ page }) => {
  const attemptIds = Array.from({ length: 1205 }, (_, index) => `attempt-${index}`)
  const fixture = await installApiFixture(page, new Map([
    ['GET /api/jobs/synthetic-job/stakeholders', {
      pareto: [{
        signature: 'sig-exact',
        count: 1205,
        attempt_ids: attemptIds,
        unit_ids: ['SN-1'],
      }],
      stations: [],
      lots: [],
    }],
  ]))

  await page.goto('/?job=synthetic-job&tab=engineer&drill_signature=sig-exact')

  await expect(page.getByText(/1205 matching attempts/)).toBeVisible()
  const saved = await page.evaluate(() => sessionStorage.getItem('cotrace-workspace:shared-workspace'))
  expect(saved).not.toContain('attempt-1204')
  expect(fixture.unexpected).toEqual([])
})

test('Back returns from an Engineer drill-down to the prior Stakeholders scope', async ({ page }) => {
  const scopedStakeholder = {
    ...stakeholderView,
    summary: {
      ...stakeholderView.summary,
      total_runs: 1,
      failed_attempts: 1,
      unique_units: 1,
      failed: 1,
      fpy_total: 1,
      latest_yield_total: 1,
      additional_attempt_share: 0,
    },
    pareto: [{
      signature: 'sig-back',
      reason: 'Fixture failure',
      count: 1,
      total: 1,
      cum_count: 1,
      pct: 100,
      cum_pct: 100,
      attempt_ids: ['attempt-1'],
      unit_ids: ['SN-1'],
    }],
  }
  const fixture = await installApiFixture(page, new Map([
    ['GET /api/jobs/synthetic-job/stakeholders', scopedStakeholder],
  ]))
  await page.goto('/')
  await page.getByRole('button', { name: 'Recent batches' }).click()
  await page.getByRole('button', { name: /Synthetic batch/ }).click()
  await page.getByRole('button', { name: 'Stakeholders', exact: true }).click()
  const metric = page.getByText('First observed pass rate', { exact: true }).first()
  const comparisonSummary = page.getByText('Qualified comparison', { exact: true })
  await expect(metric).toBeVisible()
  await expect(comparisonSummary).toBeVisible()
  expect((await metric.boundingBox()).y).toBeLessThan((await comparisonSummary.boundingBox()).y)
  await expect(page.getByLabel('Target metric')).toBeHidden()
  await comparisonSummary.click()
  await expect(page.getByLabel('Target metric')).toBeVisible()
  await page.getByRole('button', { name: 'Fixture failure' }).click()
  await expect(page.getByRole('heading', { name: 'Engineer view' })).toBeVisible()

  await page.goBack()

  await expect(page.getByRole('heading', { name: 'Synthetic batch' })).toBeVisible()
  await expect(page).toHaveURL(/tab=stakeholders/)
  expect(fixture.unexpected).toEqual([])
})

test('Engineer Back restores queue focus and action drafts survive tab navigation', async ({ page }) => {
  const failure = {
    unit_id: 'attempt-1',
    serial_number: 'SN-1',
    product_code: 'P1',
    result: 'FAIL',
    classification: 'fail',
    error_code: 'E1',
    error_message: 'Fixture failure',
    failing_step: 'Power check',
    duration_s: 2,
    start_time: '2026-09-24T08:00:00',
    analysis_source: 'llm',
    analysis_context_source: 'error_message',
    root_cause: 'Fixture contact',
    suggested_solution: 'Inspect fixture',
    redacted_snippet: 'first line\nmatching evidence\nthird line',
    evidence_references: [{
      kind: 'log_excerpt',
      reference_id: 'log:attempt-1:2-2',
      label: 'Redacted DebugLog excerpt',
      line_start: 2,
      line_end: 2,
    }],
  }
  const fixture = await installApiFixture(page, new Map([
    ['GET /api/jobs/synthetic-job/units', {
      units: [{
        serial_number: 'SN-1',
        unit_id: 'attempt-1',
        classification: 'fail',
        result: 'FAIL',
        attempt_count: 1,
        failure_count: 1,
        final: failure,
        failures: [failure],
      }],
      run_count: 1,
    }],
  ]))
  await page.goto('/?job=synthetic-job&tab=engineer')

  await page.getByRole('button', { name: 'Details' }).click()
  await expect(page.getByRole('button', { name: 'Back', exact: true })).toBeVisible()
  await page.getByText('Feedback and actions', { exact: true }).click()
  await page.getByLabel('Action assignee').fill('Product team')
  await page.getByRole('button', { name: 'Admin', exact: true }).click()
  await page.getByLabel('Password').fill('fixture-password')
  await page.getByRole('button', { name: 'Enter Admin' }).click()
  await page.getByRole('button', { name: 'Exit Admin' }).click()
  await expect(page.getByLabel('Action assignee')).toHaveValue('Product team')
  await page.getByRole('button', { name: 'Stakeholders', exact: true }).click()
  await page.getByRole('button', { name: 'Engineer', exact: true }).click()
  await page.getByText('Feedback and actions', { exact: true }).click()
  await expect(page.getByLabel('Action assignee')).toHaveValue('Product team')
  await page.getByText('Evidence and sources', { exact: true }).click()
  const reference = page.getByRole('button', { name: /Redacted DebugLog excerpt/ })
  await reference.click()
  await page.getByLabel('Filter log lines').fill('matching')
  await reference.click()
  await expect(page.getByLabel('Filter log lines')).toHaveValue('matching')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('button', { name: 'Back', exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Back', exact: true }).click()

  await expect(page.getByRole('button', { name: 'Details' })).toBeFocused()
  await expect(page.getByLabel('Filter by serial number').getByRole('option', { name: 'Failing units' })).toHaveCount(0)
  expect(fixture.unexpected).toEqual([])
})