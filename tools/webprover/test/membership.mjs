// Opt-in integration test. The SDK downloads the depth-16 proving artifacts on first use.
import assert from 'node:assert/strict';
import { Group, Identity, verifyProof } from '@semaphore-protocol/core';
import { prove } from '../src/prover.js';

const privateKey = 'synthetic-member';
const group = new Group([privateKey, 'second-member'].map(key => new Identity(key).commitment));
const args = { privateKey, members: group.members.map(String), onchainRoot: group.root.toString(),
  message: 'm:synthetic', scope: 'cmp:fixture' };
const p = await prove(args);
const proof = { merkleTreeDepth: p.merkle_tree_depth, merkleTreeRoot: p.merkle_tree_root,
  message: p.message, scope: p.scope, points: p.points, nullifier: p.nullifier };
assert.equal(await verifyProof(proof), true);
assert.equal(await verifyProof({ ...proof, message: '42' }), false);
assert.equal(await verifyProof({ ...proof, scope: '42' }), false);
await assert.rejects(prove({ ...args, privateKey: 'outsider' }), /PROVER_FAILURE/);
const next = await prove({ ...args, scope: 'cmp:separate' });
assert.notEqual(p.nullifier, next.nullifier);
console.log('Semaphore proof, message, scope, non-member and separate nullifier checks passed.');
process.exit(0);
