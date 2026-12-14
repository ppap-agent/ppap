import type {components} from '../generated/openapi'
import {multipleDistinctReports, packageOutcomeError, taskPackageScopeError, type AnyReportReference} from './result-projection.ts'

export type AuditReportReference = AnyReportReference
export type AuditReportArtifact = components['schemas']['AuditReportArtifact']
export type AuditReportPackage = components['schemas']['AuditReportPackage']
export type AuditPackageReport = components['schemas']['AuditPackageReport']
export type AuditReportAdapter = {
  readPdf: (reference: AuditReportReference, artifact: AuditReportArtifact) => Promise<Blob>
  regenerate?: (reference: AuditReportReference, requestId: string) => Promise<components['schemas']['AuditReportUpdate']>
  readRegeneration?: (reference: AuditReportReference, requestId: string) => Promise<components['schemas']['AuditReportUpdate']>
  createPackage?: (reports: AuditReportReference[], requestId: string) => Promise<AuditReportPackage>
  retryPackage?: (job: AuditReportPackage, requestId: string) => Promise<AuditReportPackage>
  readPackage?: (requestId: string) => Promise<AuditReportPackage>
  readPackageFile?: (job: AuditReportPackage) => Promise<Blob>
  /** Has an ended round's missing package report generated once; the server keys it by round and attempt, free of charge.
   * It answers with the report as it now stands, a failed one included; a refusal rejects with the server's reason. */
  requestPackageReport?: (taskId: string, request: {round_id: string; result_attempt: number}) => Promise<AuditPackageReport>
}

/** The reason of a refusal the server stated (a 4xx reply), or null for a reply that was lost, timed out or failed on the
 * server, whose outcome is unknown and is only read back. */
export function statedRefusal(cause: unknown): string | null {
  const status = cause instanceof Error ? (cause as Error & {status?: unknown}).status : undefined
  return typeof status === 'number' && status >= 400 && status < 500 ? (cause as Error).message : null
}

export async function readReportPackage(adapter: Pick<AuditReportAdapter, 'readPackage'>, requestId: string): Promise<AuditReportPackage> {
  if (!adapter.readPackage) throw new Error('zip_read_unavailable')
  const job = await adapter.readPackage(requestId)
  if (!job || job.receipt.request_id !== requestId || !multipleDistinctReports(job.reports) || packageOutcomeError(job) || job.state === 'ready' && (!job.package_id || !job.artifact?.artifact_id || job.artifact.content_type !== 'application/zip' || job.artifact.byte_size <= 0)) throw new Error('package_link_mismatch')
  return job
}

export async function readTaskReportPackage(adapter: Pick<AuditReportAdapter, 'readPackage'>, task: components['schemas']['AuditTask'], requestId: string): Promise<AuditReportPackage> {
  const job = await readReportPackage(adapter, requestId)
  if (taskPackageScopeError({...task, report_package: job})) throw new Error('package_link_mismatch')
  return job
}

export async function readReportPdf(adapter: Pick<AuditReportAdapter, 'readPdf'>, reference: AuditReportReference, artifact: AuditReportArtifact): Promise<Blob> {
  const blob = await adapter.readPdf(structuredClone(reference), structuredClone(artifact))
  if (artifact.content_type !== 'application/pdf' || blob.type !== 'application/pdf' || blob.size !== artifact.byte_size || await blob.slice(0, 5).text() !== '%PDF-') throw new Error('invalid_pdf_artifact')
  return blob
}

export async function readReportZip(adapter: Pick<AuditReportAdapter, 'readPackageFile'>, job: AuditReportPackage): Promise<Blob> {
  if (!adapter.readPackageFile) throw new Error('zip_read_unavailable')
  const artifact = job.artifact
  if (packageOutcomeError(job) || job.receipt.state !== 'accepted' || job.state !== 'ready' || !job.package_id || !artifact?.artifact_id || artifact.content_type !== 'application/zip' || artifact.byte_size <= 0) throw new Error('invalid_zip_artifact')
  const blob = await adapter.readPackageFile(structuredClone(job))
  if (blob.type !== 'application/zip' || blob.size !== artifact.byte_size || await blob.slice(0, 2).text() !== 'PK') throw new Error('invalid_zip_artifact')
  return blob
}
