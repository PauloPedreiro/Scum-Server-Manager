import { useEffect, useState } from 'react';
import { getApi } from './server';
import { normalizeMapRecords, type MapRecord, type MapRecordResult } from '@/utils/mapRecords';

export interface RecordLayer extends MapRecordResult {
  status: 'idle' | 'loading' | 'success' | 'error';
  error?: string;
  fetchedAt?: number;
}

const empty = (): RecordLayer => ({ records: [], total: 0, status: 'idle' });

/** Polls only existing GET routes, with no forced RCON checks. */
export function useMapRecords(kind: MapRecord['kind'], enabled: boolean, refresh: number): RecordLayer {
  const [state, setState] = useState<RecordLayer>(empty);
  useEffect(() => {
    if (!enabled) {
      setState(empty());
      return;
    }
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    const fetchLayer = async () => {
      setState(prev => ({ ...prev, status: 'loading', error: undefined }));
      try {
        const api = await getApi();
        const path = kind === 'player' ? '/players/online?force_check=false' : '/vehicles/ownership/current';
        const { data } = await api.get(path, { signal: controller.signal });
        const result = normalizeMapRecords(data, kind);
        if (!stopped) setState({ ...result, status: 'success', fetchedAt: Date.now() });
      } catch (e) {
        if (!stopped) setState({ ...empty(), status: 'error', error: e instanceof Error ? e.message : 'INVALID_RESPONSE' });
      } finally {
        if (!stopped) timer = setTimeout(fetchLayer, 60000);
      }
    };
    void fetchLayer();
    return () => {
      stopped = true;
      controller.abort();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [enabled, kind, refresh]);
  return enabled ? state : empty();
}
