import { test } from 'node:test';
import assert from 'node:assert/strict';
import { normalizeMapRecords, matchesMapRecord, mapRecordSector } from '../src/utils/mapRecords.ts';

test('players: accepts the existing online monitor shape and skips invalid positions', () => {
  const p = (name, x, y, z) => ({ player_name: name, last_coordinates: {x, y, z}, last_activity: '2026-12-26T20:00:00Z' });
  const result = normalizeMapRecords({ success: true, data: { status: 'monitoring', players: {
    '123': p('Maria', 120, -100, 20),
    '456': p('Offline position', null, 0, 0),
    '789': p('Zero sentinel', 0, 0, 0),
    '777': p('Not numeric', '1', 20, 30),
  } } }, 'player');
  assert.equal(result.total, 4);
  assert.equal(result.records.length, 1);
  assert.equal(result.records[0].steamId, '123');
  assert.equal(result.records[0].name, 'Maria');
  assert.equal(result.records[0].timestamp, '2026-12-26T20:00:00Z');
});
test('players: monitor stopped is an error, not a live zero count', () => {
  assert.throws(() => normalizeMapRecords({ success: true, data: {status: 'stopped', players: {}} }, 'player'), /MONITOR_UNAVAILABLE/);
});
test('vehicles: only active registration, stable ID, no invented coordinates', () => {
  const v = (id, status, x = 200) => ({ vehicle_entity_id:id,status,location_x:x,location_y:150,location_z:0,player_name:'Ana',steam_id:'123',vehicle_class:'Rager',last_ownership_change:'2026-12-10' });
  const result = normalizeMapRecords({ success:true,data:{vehicles:[v(42,0),v(42,0),v(43,1),v(44,3),v(45,0,null)]}}, 'vehicle');
  assert.equal(result.total, 2);
  assert.equal(result.records.length, 1);
  assert.equal(result.records[0].entityId,'42');
  assert.equal(result.records[0].timestamp,'2026-12-10');
  for (const q of ['ANA','123','rager','42','']) assert.ok(matchesMapRecord(result.records[0],q));
  assert.equal(matchesMapRecord(result.records[0],'no match'),false);
});
test('invalid API responses do not look like empty map', () => {
  assert.throws(() => normalizeMapRecords({success:false},'vehicle'));
  assert.throws(() => normalizeMapRecords({success:true,data:{vehicles:{}}},'vehicle'));
});
test('sector labels match the image grid, not reversed', () => {
  assert.equal(mapRecordSector(10,10,1080,1080),'D4');
  assert.equal(mapRecordSector(1079,1079,1080,1080),'Z0');
  assert.equal(mapRecordSector(500,500,1080,1080),'B2');
});
