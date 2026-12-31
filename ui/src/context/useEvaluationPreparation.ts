import { useCallback, useLayoutEffect, useRef, useState } from 'react';

export function useEvaluationPreparation(referenceId: string | undefined, primaryTraceId?: string) {
  const [isPreparingEvaluation, setIsPreparing] = useState(false);
  const active = useRef<AbortController | null>(null);

  const cancelPreparation = useCallback(() => {
    active.current?.abort();
    active.current = null;
    setIsPreparing(false);
  }, []);

  // A late span can change the primary trace of a live session without changing its ID.
  useLayoutEffect(() => cancelPreparation, [referenceId, primaryTraceId, cancelPreparation]);

  const startPreparation = () => {
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    setIsPreparing(true);
    return {
      signal: controller.signal,
      finish: () => {
        // A failed download can leave other traces in flight.
        if (active.current === controller) cancelPreparation();
      },
    };
  };

  return { isPreparingEvaluation, startPreparation, cancelPreparation };
}
