import { useState, useEffect } from 'react'
import { api } from '../lib/api'
import type { AIBOM, PromotionDecision, RegistryEntry, EvalCardData } from '../lib/types'

export function useModel() {
  const [aibom, setAibom] = useState<AIBOM | null>(null)
  const [promotion, setPromotion] = useState<PromotionDecision | null>(null)
  const [registry, setRegistry] = useState<RegistryEntry | null>(null)
  const [evalcard, setEvalcard] = useState<EvalCardData | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    Promise.all([
      api.model.aibom().then(setAibom),
      api.model.promotion().then(setPromotion),
      api.model.registry().then(setRegistry),
      // Optional evidence: 404 just means no qualification run has produced
      // a card in this workspace yet — that is an honest absence, not an
      // error, so it resolves to null instead of failing the hook.
      api.model.evalcard().then(setEvalcard).catch(() => setEvalcard(null)),
    ])
      .catch(() => {})
      .finally(() => setLoading(false))
  }, [])

  return { aibom, promotion, registry, evalcard, loading }
}
