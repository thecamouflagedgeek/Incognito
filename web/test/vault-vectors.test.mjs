// Real WebCrypto interoperability tests for the browser vault client.
// Run with: node --experimental-transform-types test/vault-vectors.test.mjs
// Node's WebCrypto implements the same standard API used by browsers. This was not run in a real
// browser automation environment; see docs/SECURE_EVIDENCE_AND_INTEGRITY.md.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

import {
  VaultError,
  base64ToBytes,
  b64urlToBytes,
  bytesToB64url,
  decryptVaultEvidence,
  verifyRecipientCertificate,
  verifyRecipients,
} from '../src/services/vaultCrypto.ts';

const fixture = JSON.parse(
  await readFile(new URL('../../shared/security_test_vectors.json', import.meta.url), 'utf8'),
);
const recipient = fixture.recipient;
const certs = fixture.certificates;
const authorityPem = fixture.authority_public_pem;
const authorityRaw = fixture.authority_public_b64url;
const authorityKeyId = fixture.authority_key_id;

async function expectCode(fn, code) {
  await assert.rejects(fn, (err) => err instanceof VaultError && err.code === code);
}

test('verifies signed certificates with PEM and raw authority keys; rejects substitution', async () => {
  const valid = await verifyRecipientCertificate(certs.valid, authorityPem, {
    expectedAuthorityKeyId: authorityKeyId,
  });
  assert.equal(valid.recipient_id, 'usr_elena');
  await verifyRecipientCertificate(certs.valid, authorityRaw, { expectedAuthorityKeyId: authorityKeyId });

  // Attacker swaps the public key but keeps the old certificate signature.
  const swapped = { ...certs.valid, public_key: fixture.attacker_public_key_b64url };
  await expectCode(() => verifyRecipientCertificate(swapped, authorityPem), 'invalid_signature');
  // Attacker signs with their own authority key using the same authority_key_id.
  await expectCode(() => verifyRecipientCertificate(certs.attacker_signed, authorityPem), 'invalid_signature');
  await expectCode(() => verifyRecipientCertificate(certs.expired, authorityPem), 'certificate_expired');
  await expectCode(() => verifyRecipientCertificate(certs.revoked, authorityPem), 'certificate_revoked');
  await expectCode(
    () => verifyRecipientCertificate(certs.valid, authorityPem, { expectedAuthorityKeyId: 'other' }),
    'authority_mismatch',
  );
});

test('recipient verification rejects response field substitution, rogue rotation and rollback', async () => {
  const body = (cert) => ({
    recipients: [
      {
        recipient_id: cert.recipient_id,
        key_id: cert.key_id,
        key_version: cert.key_version,
        public_key: cert.public_key,
        certificate: cert,
      },
    ],
  });
  const first = await verifyRecipients(body(certs.valid), authorityPem, {
    expectedAuthorityKeyId: authorityKeyId,
  });
  assert.equal(first.recipients[0].key_version, 1);
  assert.equal(first.pins.usr_elena.keyVersion, 1);
  const rotated = await verifyRecipients(body(certs.rotated_v2), authorityPem, {
    expectedAuthorityKeyId: authorityKeyId,
    pins: first.pins,
  });
  assert.equal(rotated.recipients[0].key_id, 'recipient-usr_elena-2');
  assert.equal(rotated.pins.usr_elena.keyVersion, 2);

  await expectCode(
    () =>
      verifyRecipients(body(certs.rogue_v2), authorityPem, {
        expectedAuthorityKeyId: authorityKeyId,
        pins: first.pins,
      }),
    'unauthenticated_key_replacement',
  );
  await expectCode(
    () =>
      verifyRecipients(body(certs.valid), authorityPem, {
        expectedAuthorityKeyId: authorityKeyId,
        pins: rotated.pins,
      }),
    'key_rollback_rejected',
  );
  const forged = {
    recipients: [
      {
        recipient_id: 'usr_elena',
        key_id: recipient.key_id,
        public_key: fixture.attacker_public_key_b64url,
        certificate: certs.valid,
      },
    ],
  };
  await expectCode(
    () => verifyRecipients(forged, authorityPem, { expectedAuthorityKeyId: authorityKeyId }),
    'certificate_field_mismatch',
  );
  await expectCode(() => verifyRecipients(body(certs.valid), ''), 'registry_authority_unavailable');
});

test('decrypts real Python-generated v2 vector and requires expected context', async () => {
  const vec = fixture.python_v2;
  const ct = base64ToBytes(vec.ciphertext_b64);
  const result = await decryptVaultEvidence(vec.envelope, ct, recipient.recipient_id,
    recipient.private_key_b64url, {
      expectedCaseId: vec.case_id,
      expectedEvidenceId: vec.evidence_id,
    });
  assert.deepEqual(Buffer.from(result.plaintext), Buffer.from(fixture.plaintext_b64, 'base64'));

  await expectCode(
    () => decryptVaultEvidence(vec.envelope, ct, recipient.recipient_id, recipient.private_key_b64url),
    'context_required',
  );
  await expectCode(
    () => decryptVaultEvidence(vec.envelope, ct, recipient.recipient_id, recipient.private_key_b64url, {
      expectedCaseId: 'INC-OTHER',
      expectedEvidenceId: vec.evidence_id,
    }),
    'case_mismatch',
  );
  await expectCode(
    () => decryptVaultEvidence(vec.envelope, ct, recipient.recipient_id, recipient.private_key_b64url, {
      expectedCaseId: vec.case_id,
      expectedEvidenceId: 'EVD-OTHER99',
    }),
    'evidence_mismatch',
  );
  // Top-level key_id / display_name modifications must fail authentication.
  for (const change of [{ key_id: 'dek-forged' }, { display_name: 'evil.txt' }]) {
    const bad = { ...vec.envelope, ...change };
    await expectCode(
      () => decryptVaultEvidence(bad, ct, recipient.recipient_id, recipient.private_key_b64url, {
        expectedCaseId: vec.case_id,
        expectedEvidenceId: vec.evidence_id,
      }),
      'authentication_failed',
    );
  }
  // Wrong recipient key and ciphertext tampering fail.
  const otherKey = b64urlToBytes(recipient.private_key_b64url);
  otherKey[5] ^= 1;
  const wrongKeyB64 = bytesToB64url(otherKey);
  await expectCode(
    () => decryptVaultEvidence(vec.envelope, ct, recipient.recipient_id, wrongKeyB64, {
      expectedCaseId: vec.case_id,
      expectedEvidenceId: vec.evidence_id,
    }),
    'key_unwrap_failed',
  );
  const tampered = Uint8Array.from(ct);
  tampered[0] ^= 1;
  await expectCode(
    () => decryptVaultEvidence(vec.envelope, tampered, recipient.recipient_id,
      recipient.private_key_b64url, {
        expectedCaseId: vec.case_id,
        expectedEvidenceId: vec.evidence_id,
      }),
    'ciphertext_hash_mismatch',
  );
});

test('legacy v1 Python vector remains readable', async () => {
  const vec = fixture.python_v1;
  const result = await decryptVaultEvidence(vec.envelope, base64ToBytes(vec.ciphertext_b64),
    recipient.recipient_id, recipient.private_key_b64url);
  assert.deepEqual(Buffer.from(result.plaintext), Buffer.from(fixture.plaintext_b64, 'base64'));
});

test('missing WebCrypto fails closed with an explicit error', async () => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'crypto');
  if (!descriptor || descriptor.configurable !== true) return;
  Object.defineProperty(globalThis, 'crypto', { value: undefined, configurable: true });
  try {
    await expectCode(
      () => decryptVaultEvidence(fixture.python_v2.envelope,
        base64ToBytes(fixture.python_v2.ciphertext_b64), recipient.recipient_id,
        recipient.private_key_b64url, {
          expectedCaseId: fixture.python_v2.case_id,
          expectedEvidenceId: fixture.python_v2.evidence_id,
        }),
      'webcrypto_unavailable',
    );
  } finally {
    Object.defineProperty(globalThis, 'crypto', descriptor);
  }
});
