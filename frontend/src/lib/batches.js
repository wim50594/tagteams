/**
 * Batch assignment summary for the workload UI.
 *
 * The authoritative batch computation lives in the backend
 * (WorkloadService.compute_batches); this only mirrors it for the
 * pre-launch estimate.
 */
export function batchSummary(itemCount, annotators, verifyMode, verifiersPerItem) {
  const a = annotators.length
  if (!a) return null
  if (!verifyMode) {
    return `~${Math.ceil(itemCount / a)} items/person · ${itemCount} total · ${a} people`
  }
  const k = Math.min(verifiersPerItem, a)
  const total = itemCount * k
  const base = Math.floor(total / a)
  const extra = total % a
  return `${itemCount} items × ${k} people = ${total} annotations · ` +
    (extra > 0
      ? `${extra} person(s) with ${base + 1}, ${a - extra} person(s) with ${base}`
      : `${a} people with ${base} each`)
}
