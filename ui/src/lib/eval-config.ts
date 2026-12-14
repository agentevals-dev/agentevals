import type { EvalConfig, MetricMetadata } from './types';

interface BuildEvalConfigParams {
  selectedEvaluatorNames: string[];
  judgeModel: string;
  threshold: number;
  trajectoryMatchType: string;
  metrics: MetricMetadata[];
}

export function buildEvalConfig({
  selectedEvaluatorNames,
  judgeModel,
  threshold,
  trajectoryMatchType,
  metrics,
}: BuildEvalConfigParams): EvalConfig {
  // The server rejects a threshold on a metric that only reports a value.
  const informational = new Set(metrics.filter((m) => m.informational).map((m) => m.name));
  return {
    evaluators: selectedEvaluatorNames.map((evaluatorName) => ({
      type: 'builtin',
      name: evaluatorName,
      judgeModel,
      threshold: informational.has(evaluatorName) ? undefined : threshold,
      trajectoryMatchType,
    })),
  };
}
