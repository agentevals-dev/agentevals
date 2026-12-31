import type { RunAnnotation } from './types';

export function groupAnnotationsByTrace(annotations: RunAnnotation[]): Map<string, RunAnnotation[]> {
  const byTrace = new Map<string, RunAnnotation[]>();
  for (const annotation of annotations) {
    const group = byTrace.get(annotation.traceId) ?? [];
    group.push(annotation);
    byTrace.set(annotation.traceId, group);
  }
  return byTrace;
}
