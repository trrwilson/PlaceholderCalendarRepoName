// Mirrors WakeReviewItem / WakeReviewSnapshot / WakeReviewLabel in
// backend/app/models.py — change both sides in the same commit. snake_case.

export type HumanWakeLabel = 'true_wake' | 'false_wake' | 'cat'
export type WakeReviewFilter = 'queue' | 'unlabelled' | 'likely_true' | 'likely_false' | 'unsure' | 'not_fired' | 'labelled' | 'cat'

export interface WakeReviewItem {
  /** The clip's file stem — stable id for audio, detail and labelling. */
  id: string
  captured_at: string | null
  score: number | null
  transcript: string
  reply: string
  auto_label: string | null
  signals: string[]
  human_label: HumanWakeLabel | null
  gate_decision: string | null
  needs_review: boolean
  has_session_audio: boolean
  /** Detail route only: the full clip sidecar and voice-turn metadata. */
  sidecar?: Record<string, unknown> | null
  session?: Record<string, unknown> | null
}

export interface WakeReviewSnapshot {
  recent: WakeReviewItem[]
  /** The clips `filter` selects (newest first, at most 500). */
  queue: WakeReviewItem[]
  filter?: WakeReviewFilter
  /** Every filter's total, for the chips. */
  counts?: Partial<Record<WakeReviewFilter, number>>
}
