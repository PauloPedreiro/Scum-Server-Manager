/** Last-known positions from existing SSM read endpoints, not live GPS. */
export interface MapRecord {
  id: string;
  kind: 'player' | 'vehicle';
  name: string;
  owner?: string;
  steamId?: string;
  entityId?: string;
  x: number;
  y: number;
  z: number | null;
  timestamp: string | null;
}

export interface MapRecordResult { records: MapRecord[]; total: number; }

type Obj = Record<string, unknown>;
const object = (x: unknown): x is Obj => !!x && typeof x === 'object' && !Array.isArray(x);
const str = (x: unknown): string => typeof x === 'string' ? x.trim() : typeof x === 'number' && Number.isFinite(x) ? String(x) : '';
const coord = (x: unknown): number | null => typeof x === 'number' && Number.isFinite(x) ? x : null;

export function normalizeMapRecords(payload: unknown, kind: MapRecord['kind']): MapRecordResult {
  if (!object(payload) || payload.success !== true || !object(payload.data)) throw new Error('INVALID_RESPONSE');
  const data = payload.data;
  const records = new Map<string, MapRecord>();
  let total = 0;
  if (kind === 'player') {
    if (data.status !== 'monitoring' || !object(data.players)) throw new Error('MONITOR_UNAVAILABLE');
    for (const [id, value] of Object.entries(data.players)) {
      total++;
      if (!object(value) || !object(value.last_coordinates)) continue;
      const p = value.last_coordinates;
      const x = coord(p.x), y = coord(p.y), z = coord(p.z);
      if (!id || x === null || y === null || (x === 0 && y === 0 && (z === null || z === 0))) continue;
      records.set(id, { id: 'player-' + id, kind, name: str(value.player_name) || id, steamId: id,
        x, y, z, timestamp: str(value.last_activity) || null });
    }
  } else {
    if (!Array.isArray(data.vehicles)) throw new Error('INVALID_RESPONSE');
    const counted = new Set<string>();
    for (const value of data.vehicles) {
      if (!object(value) || (value.status !== 0 && value.status !== '0')) continue;
      const id = str(value.vehicle_entity_id);
      if (!id || counted.has(id)) continue;
      counted.add(id);
      total++;
      const x = coord(value.location_x), y = coord(value.location_y), z = coord(value.location_z);
      if (x === null || y === null || (x === 0 && y === 0 && (z === null || z === 0))) continue;
      records.set(id, { id: 'vehicle-' + id, kind, name: str(value.vehicle_class) || id,
        owner: str(value.player_name), steamId: str(value.steam_id), entityId: id,
        x, y, z, timestamp: str(value.last_ownership_change) || null });
    }
  }
  return { records: [...records.values()], total };
}

export function matchesMapRecord(record: MapRecord, query: string): boolean {
  const q = query.trim().toLowerCase();
  return !q || [record.name, record.owner, record.steamId, record.entityId].some(v => v?.toLowerCase().includes(q));
}

// Grid labels on the existing image run 4 to 0 from left to right.
export function mapRecordSector(x: number, y: number, width: number, height: number): string {
  const col = Math.max(0, Math.min(4, Math.floor(x / width * 5)));
  const row = Math.max(0, Math.min(4, Math.floor(y / height * 5)));
  return 'DCBAZ'[row] + String(4 - col);
}
