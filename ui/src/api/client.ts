import { fromJson } from '@bufbuild/protobuf';
import type { JsonValue } from '@bufbuild/protobuf';
import { SessionSchema, SessionSummarySchema } from '../generated/agentevals/api/v1alpha1/views_pb';
import type { Session } from '../generated/agentevals/api/v1alpha1/views_pb';
import type {
  Annotation,
  AnnotationQueue,
  AnnotationQueueItem,
  EvalSet,
  RunResult,
  EvalConfig,
  TraceResult,
  MetricMetadata,
  StandardResponse,
  ConvertTracesResponse,
  Run,
  RunStatus,
  RunAnnotation,
  AnnotationSource,
  RunResultRow,
} from '../lib/types';
import { config } from '../config';

// Someone saved the annotation after the version the writer read. ``item`` holds the newer one.
export class AnnotationConflictError extends Error {
  readonly item: AnnotationQueueItem;

  constructor(message: string, item: AnnotationQueueItem) {
    super(message);
    this.name = 'AnnotationConflictError';
    this.item = item;
  }
}

export class StorageUnavailableError extends Error {
  constructor() {
    super(
      'Run history requires the durable storage backend. Start the server with AGENTEVALS_STORAGE_BACKEND=postgres and AGENTEVALS_DATABASE_URL set.',
    );
    this.name = 'StorageUnavailableError';
  }
}

const API_BASE_URL = `${config.api.baseUrl}/api`;

async function unwrap<T>(response: Response): Promise<T> {
  const json: StandardResponse<T> = await response.json();
  if (json.error) {
    throw new Error(json.error);
  }
  return json.data;
}

/**
 * ``groupBy`` 'auto' returns one entry per evaluation group (the grouping an evaluation applies),
 * so rows line up with results; the default 'trace' returns one entry per trace.
 */
export async function convertTraces(
  traceFiles: File[],
  groupBy: 'trace' | 'conversation' | 'auto' = 'trace',
): Promise<ConvertTracesResponse> {
  const formData = new FormData();
  traceFiles.forEach(file => formData.append('trace_files', file));
  formData.append('group_by', groupBy);

  const response = await fetch(`${API_BASE_URL}/convert`, {
    method: 'POST',
    body: formData,
  });

  if (!response.ok) {
    let errorMessage = `API error: ${response.statusText}`;
    try {
      const errorData = await response.json();
      if (errorData.detail) {
        errorMessage = errorData.detail;
      }
    } catch {
      // Fallback to statusText
    }
    throw new Error(errorMessage);
  }

  return unwrap<ConvertTracesResponse>(response);
}

export async function evaluateTracesStreaming(
  traceFiles: File[],
  evalSetFile: File | null,
  evalConfig: EvalConfig,
  onProgress: (message: string) => void,
  onTraceProgress: (traceId: string, status: string, partialResult?: TraceResult) => void,
  onComplete: (result: RunResult, annotations: RunAnnotation[] | null, annotationWarning: string | null) => void,
  onError: (error: Error) => void,
  annotationSource?: AnnotationSource | null,
  goldenTraceId?: string | null,
): Promise<void> {
  const formData = new FormData();

  traceFiles.forEach(file => {
    formData.append('trace_files', file);
  });

  if (evalSetFile) {
    formData.append('eval_set_file', evalSetFile);
  }

  formData.append('config', JSON.stringify(evalConfig));
  if (goldenTraceId) formData.append('golden_trace_id', goldenTraceId);
  if (annotationSource) {
    formData.append('annotation_queue_id', annotationSource.queueId);
    const scoredIds = annotationSource.items
      .filter(item => item.primaryTraceId !== goldenTraceId)
      .map(item => item.itemId);
    formData.append('annotation_item_ids', JSON.stringify(scoredIds));
  }

  try {
    const response = await fetch(`${API_BASE_URL}/evaluate/stream`, {
      method: 'POST',
      body: formData,
    });

    if (!response.ok) {
      throw new Error(`HTTP ${response.status}: ${response.statusText}`);
    }

    const reader = response.body!.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let eventType = '';

    while (true) {
      const { done, value } = await reader.read();

      if (done) throw new Error('The evaluation stream ended before returning a result.');

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');

      buffer = lines.pop() || '';

      for (const line of lines) {
        if (line.startsWith('event: ')) {
          eventType = line.slice(7).trim();
        } else if (line.startsWith('data: ')) {
          const eventData = JSON.parse(line.slice(6));

          if (eventType === 'performance_metrics') {
            const tm = eventData.traceMetadata ?? {};
            const partialResult: TraceResult = {
              traceId: eventData.traceId,
              numInvocations: 0,
              metricResults: [],
              conversionWarnings: [],
              performanceMetrics: eventData.performanceMetrics,
              agentName: tm.agentName,
              agentId: tm.agentId,
              sessionId: tm.sessionName,
              model: tm.model,
              responseModel: tm.responseModel,
              provider: tm.provider,
              startTime: tm.startTime,
              userInputPreview: tm.userInputPreview,
              finalOutputPreview: tm.finalOutputPreview,
            };
            onTraceProgress(eventData.traceId, 'loading', partialResult);
            eventType = '';
          } else if (eventData.error) {
            onError(new Error(eventData.error));
            return;
          } else if (eventData.done) {
            onComplete(eventData.result as RunResult, eventData.annotations ?? null, eventData.annotationWarning ?? null);
            return;
          } else if (eventData.traceProgress) {
            const tp = eventData.traceProgress;
            const partialResult = tp.partialResult as TraceResult | undefined;
            onTraceProgress(tp.traceId, tp.status || '', partialResult);
          } else if (eventData.message) {
            onProgress(eventData.message);
          }
        }
      }
    }
  } catch (error) {
    if (error instanceof Error) {
      onError(error);
    } else {
      onError(new Error('Unknown error occurred during streaming evaluation'));
    }
  }
}

export async function listRuns(options?: {
  status?: RunStatus[];
  limit?: number;
  before?: string;
}): Promise<Run[]> {
  const params = new URLSearchParams();
  (options?.status ?? []).forEach(s => params.append('status', s));
  if (options?.limit != null) params.set('limit', String(options.limit));
  if (options?.before) params.set('before', options.before);
  const query = params.toString();

  const response = await fetch(`${config.api.endpoints.runs}${query ? `?${query}` : ''}`);

  if (response.status === 503) {
    throw new StorageUnavailableError();
  }
  if (!response.ok) {
    throw new Error(`Failed to list runs: ${response.statusText}`);
  }
  return unwrap<Run[]>(response);
}

export async function getRun(runId: string): Promise<Run> {
  const response = await fetch(`${config.api.endpoints.runs}/${runId}`);
  if (response.status === 503) throw new StorageUnavailableError();
  if (!response.ok) throw new Error(`Failed to fetch run: ${response.statusText}`);
  return unwrap<Run>(response);
}

export async function getRunAnnotations(runId: string): Promise<RunAnnotation[]> {
  const response = await fetch(`${config.api.endpoints.runs}/${runId}/annotations`);
  if (response.status === 503) throw new StorageUnavailableError();
  if (!response.ok) throw new Error(`Failed to fetch run annotations: ${response.statusText}`);
  return unwrap<RunAnnotation[]>(response);
}

export async function getRunResults(runId: string): Promise<RunResultRow[]> {
  const response = await fetch(`${config.api.endpoints.runs}/${runId}/results`);
  if (response.status === 503) throw new StorageUnavailableError();
  if (!response.ok) throw new Error(`Failed to fetch run results: ${response.statusText}`);
  return unwrap<RunResultRow[]>(response);
}

let metricsPromise: Promise<MetricMetadata[]> | undefined;

// The metric catalog, fetched once per page load. A failed fetch is retried on the next call.
export function loadMetrics(): Promise<MetricMetadata[]> {
  metricsPromise ??= listMetrics().catch((error) => {
    metricsPromise = undefined;
    throw error;
  });
  return metricsPromise;
}

export async function listMetrics(): Promise<MetricMetadata[]> {
  try {
    const response = await fetch(`${API_BASE_URL}/metrics`);

    if (!response.ok) {
      throw new Error(`Failed to fetch metrics: ${response.statusText}`);
    }

    return unwrap<MetricMetadata[]>(response);
  } catch (error) {
    console.error('Failed to list metrics:', error);
    throw error;
  }
}

export async function getConfig(): Promise<{
  apiKeys: { google: boolean; anthropic: boolean; openai: boolean };
  otlp?: { httpPort: number; grpcPort: number } | null;
}> {
  const response = await fetch(`${API_BASE_URL}/config`);
  if (!response.ok) {
    throw new Error(`Failed to fetch config: ${response.statusText}`);
  }
  return unwrap(response);
}

export async function generateBugReport(diagnostics: {
  user_description: string;
  browser_info: Record<string, unknown>;
  console_logs: unknown[];
  app_state: Record<string, unknown>;
  network_errors: unknown[];
}): Promise<Blob> {
  const response = await fetch(config.api.endpoints.debugBundle, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(diagnostics),
  });

  if (!response.ok) {
    let errorMessage = `Failed to generate bug report: ${response.statusText}`;
    try {
      const errorData = await response.json();
      if (errorData.detail) {
        errorMessage = errorData.detail;
      }
    } catch {
      // Fallback to statusText
    }
    throw new Error(errorMessage);
  }

  return response.blob();
}

export async function loadBugReport(
  file: File,
): Promise<{ loadedSessions: string[]; count: number }> {
  const formData = new FormData();
  formData.append('file', file);

  const response = await fetch(config.api.endpoints.debugLoad, {
    method: 'POST',
    body: formData,
  });

  if (!response.ok) {
    let errorMessage = `Failed to load bug report: ${response.statusText}`;
    try {
      const errorData = await response.json();
      if (errorData.detail) {
        errorMessage = errorData.detail;
      }
    } catch {
      // Fallback to statusText
    }
    throw new Error(errorMessage);
  }

  return unwrap<{ loadedSessions: string[]; count: number }>(response);
}

export async function healthCheck(): Promise<{ status: string; version: string }> {
  try {
    const response = await fetch(`${API_BASE_URL}/health`);

    if (!response.ok) {
      throw new Error(`Health check failed: ${response.statusText}`);
    }

    return unwrap<{ status: string; version: string }>(response);
  } catch (error) {
    console.error('Health check failed:', error);
    throw error;
  }
}

async function annotationRequest(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<Response> {
  const response = await fetch(`${config.api.endpoints.annotationQueues}${path}`, {
    method,
    signal,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const detail = (await response.json().catch(() => null))?.detail;
    if (response.status === 409 && detail?.item) {
      throw new AnnotationConflictError(detail.message, decodeQueueItem(detail.item));
    }
    const text = typeof detail === 'string'
      ? detail
      : Array.isArray(detail) ? detail.map((d) => d?.msg).filter(Boolean).join('; ') : '';
    throw new Error(text || `Annotation request failed (${response.status})`);
  }
  // A server without these routes answers with the UI's index.html.
  if (response.status !== 204 && !response.headers.get('content-type')?.includes('json')) {
    throw new Error('This server does not support annotation queues. Upgrade agentevals.');
  }
  return response;
}

type QueueItemJson = Omit<AnnotationQueueItem, 'summary'> & { summary: JsonValue };

function decodeQueueItem(item: QueueItemJson): AnnotationQueueItem {
  return { ...item, summary: fromJson(SessionSummarySchema, item.summary, { ignoreUnknownFields: true }) };
}

export async function listAnnotationQueues(): Promise<AnnotationQueue[]> {
  return unwrap(await annotationRequest(''));
}

export async function queueChanges(sessions: Record<string, string>, signal: AbortSignal): Promise<Record<string, string[]>> {
  return unwrap(await annotationRequest('/changes', 'POST', { sessions }, signal));
}

export async function createAnnotationQueue(name: string): Promise<AnnotationQueue> {
  return unwrap(await annotationRequest('', 'POST', { name }));
}

export async function deleteAnnotationQueue(queueId: string): Promise<void> {
  await annotationRequest(`/${queueId}`, 'DELETE');
}

export async function addQueueItem(queueId: string, sessionId: string, primaryTraceId: string): Promise<void> {
  await annotationRequest(`/${queueId}/items`, 'POST', { sessionId, primaryTraceId });
}

const QUEUE_PAGE_SIZE = 100;

export async function listQueueItems(queueId: string): Promise<AnnotationQueueItem[]> {
  const items: AnnotationQueueItem[] = [];
  for (;;) {
    const last = items.at(-1);
    const after = last
      ? `&after_created_at=${encodeURIComponent(last.createdAt)}&after_item_id=${last.itemId}`
      : '';
    const page = await unwrap<QueueItemJson[]>(
      await annotationRequest(`/${queueId}/items?limit=${QUEUE_PAGE_SIZE}${after}`),
    );
    items.push(...page.map(decodeQueueItem));
    if (page.length < QUEUE_PAGE_SIZE) return items;
  }
}

export async function deleteQueueItem(queueId: string, itemId: string): Promise<void> {
  await annotationRequest(`/${queueId}/items/${itemId}`, 'DELETE');
}

export async function annotateQueueItem(
  queueId: string,
  itemId: string,
  annotation: Pick<Annotation, 'label' | 'comment'>,
  replaces: string | null,
): Promise<AnnotationQueueItem> {
  return decodeQueueItem(
    await unwrap(await annotationRequest(`/${queueId}/items/${itemId}/annotation`, 'PUT', { ...annotation, replaces })),
  );
}

export async function getQueueItemSession(queueId: string, itemId: string): Promise<Session> {
  const response = await annotationRequest(`/${queueId}/items/${itemId}/session`);
  return fromJson(SessionSchema, await response.json(), { ignoreUnknownFields: true });
}

export async function getQueueItemTrace(queueId: string, itemId: string, signal: AbortSignal): Promise<Blob> {
  return (await annotationRequest(`/${queueId}/items/${itemId}/trace`, 'GET', undefined, signal)).blob();
}

export async function createQueueItemEvalSet(
  queueId: string, itemId: string, evalSetId: string, signal: AbortSignal,
): Promise<EvalSet> {
  const data = await unwrap<{ evalSet: EvalSet }>(
    await annotationRequest(`/${queueId}/items/${itemId}/eval-set`, 'POST', { evalSetId }, signal),
  );
  return data.evalSet;
}
