// Typed API client for the Verbatim backend.
import type {
  ArmStreamRequest,
  DetectionOut,
  DetectionState,
  HealthOut,
  HeartbeatOut,
  MarketOut,
  PatternOut,
  StreamOut,
} from './types';

const BASE = '/api';

class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = (await res.json()) as { detail?: string };
      if (body && typeof body.detail === 'string') detail = body.detail;
    } catch {
      // ignore body parse errors
    }
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export interface DetectionQuery {
  state?: DetectionState;
  market_id?: number;
  limit?: number;
}

export const api = {
  health(): Promise<HealthOut> {
    return request<HealthOut>('/health');
  },

  markets(): Promise<MarketOut[]> {
    return request<MarketOut[]>('/markets');
  },

  patterns(marketId: number): Promise<PatternOut[]> {
    return request<PatternOut[]>(`/markets/${marketId}/patterns`);
  },

  addPattern(marketId: number, phrase: string): Promise<PatternOut[]> {
    return request<PatternOut[]>(`/markets/${marketId}/patterns`, {
      method: 'POST',
      body: JSON.stringify({ phrase }),
    });
  },

  setPatternActive(patternId: number, active: boolean): Promise<PatternOut> {
    return request<PatternOut>(`/patterns/${patternId}`, {
      method: 'PATCH',
      body: JSON.stringify({ active }),
    });
  },

  armMarket(marketId: number, armed: boolean): Promise<MarketOut> {
    return request<MarketOut>(`/markets/${marketId}/arm`, {
      method: 'POST',
      body: JSON.stringify({ armed }),
    });
  },

  detections(query: DetectionQuery = {}): Promise<DetectionOut[]> {
    const params = new URLSearchParams();
    if (query.state) params.set('state', query.state);
    if (query.market_id != null) params.set('market_id', String(query.market_id));
    if (query.limit != null) params.set('limit', String(query.limit));
    const qs = params.toString();
    return request<DetectionOut[]>(`/detections${qs ? `?${qs}` : ''}`);
  },

  detection(id: number): Promise<DetectionOut> {
    return request<DetectionOut>(`/detections/${id}`);
  },

  streams(): Promise<StreamOut[]> {
    return request<StreamOut[]>('/streams');
  },

  armStream(body: ArmStreamRequest): Promise<StreamOut> {
    return request<StreamOut>('/streams/arm', {
      method: 'POST',
      body: JSON.stringify(body),
    });
  },

  disarmStream(id: number): Promise<StreamOut> {
    return request<StreamOut>(`/streams/${id}/disarm`, { method: 'POST' });
  },

  heartbeats(limit?: number): Promise<HeartbeatOut[]> {
    const qs = limit != null ? `?limit=${limit}` : '';
    return request<HeartbeatOut[]>(`/heartbeats${qs}`);
  },
};

export { ApiError };
