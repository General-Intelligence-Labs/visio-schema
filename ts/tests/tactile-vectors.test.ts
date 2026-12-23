import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fromBinary, toBinary } from '@bufbuild/protobuf';
import {
  TactileLayoutSchema,
} from '../src/gen/visio_schema/v1/calibration/tactile_pb.js';
import { NANOPB_MAX_COUNT } from '../src/gen/visio_schema/wire/nanopb_bounds.js';
import { loadGolden } from './golden.js';

const vectors = loadGolden('tactile_vectors.txt');

test('means capacity belongs to the device', () => {
  const layout = fromBinary(
    TactileLayoutSchema, vectors.get('oversized.layout')!,
  );
  assert.equal(layout.zero?.means.length, 1025);
  assert.equal(
    NANOPB_MAX_COUNT['visio_schema.v1.calibration.TactileLayout.Zero.means'],
    1024,
  );
});

test('old tactile layout remains unchanged', () => {
  const raw = vectors.get('legacy.layout')!;
  const layout = fromBinary(TactileLayoutSchema, raw);
  assert.equal(layout.zero, undefined);
  assert.equal(layout.groups[0]?.fields[0]?.type, 4);
  assert.equal(layout.points[0]?.part, 'thumb');
  assert.deepEqual(toBinary(TactileLayoutSchema, layout), raw);
});

for (const [name, count, stride] of [
  ['moxian.layout', 460, 1],
  ['tachin.layout', 1024, 2],
] as const) {
  test(`${name} keeps means and identity`, () => {
    const raw = vectors.get(name)!;
    const layout = fromBinary(TactileLayoutSchema, raw);
    const zero = layout.zero;
    assert.ok(zero);
    assert.equal(zero.unit, 'glove-1');
    assert.equal(zero.bindingGeneration, 9007199254740993n);
    assert.equal(zero.calibrationId, 'boot-a/zero-1');
    assert.equal(zero.startTime?.seconds, 9007199254n);
    assert.equal(zero.endTime?.seconds, 9007199259n);
    assert.equal(zero.startTime?.nanos, 123);
    assert.equal(zero.endTime?.nanos, 123);
    assert.equal(zero.sampleCount, 4n);
    assert.equal(zero.scalarStrideBytes, stride);
    assert.equal(zero.means.length, count);
    for (let i = 0; i < count; ++i) {
      assert.equal(zero.means[i], stride === 1 ? i % 255 + 0.25 : i - 511.5);
    }
    assert.deepEqual(toBinary(TactileLayoutSchema, layout), raw);
  });
}
